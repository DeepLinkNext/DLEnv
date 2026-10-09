from pathlib import Path
import torch,ray,json
from hydra import initialize_config_dir,compose
from torch.utils.data import SequentialSampler
from verl.trainer.ppo import ray_trainer as rt
from verl.trainer.ppo.core_algos import agg_loss
from verl import DataProto
from verl.utils import tensordict_utils as tu
from tensordict import TensorDict
import argparse
parser=argparse.ArgumentParser()
parser.add_argument("--config-directory",required=True,type=Path)
Q=parser.parse_args().config_directory.resolve()
with initialize_config_dir(version_base=None,config_dir=str(Q)):config=compose(config_name='train')
assert config.trainer.n_gpus_per_node==7 and config.actor_rollout_ref.rollout.tensor_model_parallel_size==1 and config.actor_rollout_ref.actor.fsdp_config.ulysses_sequence_parallel_size==1
results=[]
class Dataset:
 def __len__(self):return 41099
 def __getitem__(self,i):return i
owner=rt.RayPPOTrainer.__new__(rt.RayPPOTrainer);owner.config=config
ds=Dataset();owner._create_dataloader(ds,[0,1,2,3],lambda x:x,SequentialSampler(ds));batches=list(owner.train_dataloader);ids=[x for b in batches for x in b]
assert ids==list(range(41099)) and len(batches)==2936 and len(batches[-1])==9
results.append({'name':'official_loader_full_unique_epoch','tasks':len(ids),'batches':len(batches),'tail_tasks':len(batches[-1])})
def make(n):
 return DataProto.from_dict(tensors={'sample_index':torch.arange(n),'response_mask':torch.ones(n,3,dtype=torch.long),'attention_mask':torch.ones(n,6,dtype=torch.long),'input_ids':torch.arange(n*6).reshape(n,6),'responses':torch.ones(n,3,dtype=torch.long)})
for n in [56,36,12,8,7]:
 b=make(n);original=b.batch['response_mask'].clone();p,pos=rt._pad_actor_compute_batch(b,7)
 assert torch.equal(b.batch['response_mask'],original) and len(p)%7==0
 real=pos if pos is not None else list(range(n))
 assert p.select_idxs(real).batch['sample_index'].tolist()==list(range(n))
 mask=p.batch['response_mask'];assert int(mask.sum())==n*3 and len([v for v in mask.sum(-1) if v>0])==n
 assert all(int(chunk.sum())>0 for chunk in mask.chunk(7))
 for mode in ['token-mean','token-sum','seq-mean-token-sum','seq-mean-token-mean','seq-mean-token-sum-norm']:
  w=torch.tensor(1.25,requires_grad=True);baseline=agg_loss((torch.arange(n*3,dtype=torch.float32).reshape(n,3)+1)*w,torch.ones(n,3),mode);baseline.backward();expected=w.grad.clone()
  w=torch.tensor(1.25,requires_grad=True);padded_losses=(p.batch['sample_index'].unsqueeze(1)*3+torch.arange(3)+1).float()*w
  losses=[agg_loss(l,m,mode,dp_size=7,batch_num_tokens=n*3,global_batch_size=n) for l,m in zip(padded_losses.chunk(7),mask.chunk(7))]
  reduced=sum(losses)/7;assert torch.isfinite(reduced);reduced.backward();assert torch.allclose(w.grad,expected,rtol=1e-5,atol=1e-5),(n,mode,w.grad,expected)
 results.append({'name':'native_padding_real_identity_mask_and_loss_gradient','real_rows':n,'transport_rows':len(p),'loss_modes':5})
try:rt._pad_actor_compute_batch(make(4),7)
except ValueError:results.append({'name':'underfilled_rank_batch_rejected'})
else:raise AssertionError('underfilled DP batch accepted')
saved=rt.left_right_2_no_padding;rt.left_right_2_no_padding=lambda td:td
class Group:
 _dispatch_info={'actor':list(range(7))}
 def update_actor(self,td):
  self.data=td;out=TensorDict({},batch_size=[]);tu.assign_non_tensor(out,metrics={'mfu':0.0});return out
for n,padded in [(56,56),(36,42)]:
 owner=rt.RayPPOTrainer.__new__(rt.RayPPOTrainer);owner.config=config;owner.distillation_config=None;owner.actor_rollout_wg=Group();owner._update_actor(make(n));td=owner.actor_rollout_wg.data
 assert len(td)==padded and tu.get(td,'global_batch_size')==n and tu.get(td,'mini_batch_size')==padded
 for rank in range(7):
  part=td[rank*(padded//7):(rank+1)*(padded//7)];items=list(tu.make_iterator(part,mini_batch_size=padded//7,epochs=1,seed=0,dataloader_kwargs={'shuffle':False}));assert len(items)==1
 results.append({'name':'actual_actor_transaction_and_native_iterator','real_rows':n,'transport_rows':padded,'loss_global_count':n})
rt.left_right_2_no_padding=saved
assert not torch.cuda.is_initialized() and not ray.is_initialized()
print(json.dumps({'passed':len(results),'failed':0,'skipped':0,'results':results,'cuda_initialized':False,'ray_initialized':False,'new_models_or_business_runs':0,'scope':'actual loader/protocol/actor metadata/iterator and five native loss gradient modes on CPU; real GPU ranks still pending'}))
