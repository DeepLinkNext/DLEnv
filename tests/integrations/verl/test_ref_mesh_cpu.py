from pathlib import Path
import torch,json,ray
from verl.trainer.ppo import ray_trainer as rt
from verl import DataProto
from verl.utils import tensordict_utils as tu
from tensordict import TensorDict
original=(rt.left_right_2_no_padding,rt.no_padding_2_padding)
rt.left_right_2_no_padding=lambda x:x;rt.no_padding_2_padding=lambda x,td:x
class Group:
 def __init__(self,role):self._dispatch_info={role:list(range(7))};self.role=role
 def output(self,data):
  assert len(data)==42
  self.no_lora=tu.get(data,'no_lora_adapter',False)
  return TensorDict({'log_probs':data['sample_index'].float().unsqueeze(-1).repeat(1,3)},batch_size=[42])
 def compute_ref_log_prob(self,data):assert self.role=='ref';return self.output(data)
 def compute_log_prob(self,data):assert self.role=='actor';return self.output(data)
 def _query_dispatch_info(self,role):raise AssertionError('Incorrect mesh role '+role)
results=[]
for in_actor in [False,True]:
 owner=rt.RayPPOTrainer.__new__(rt.RayPPOTrainer);owner.ref_in_actor=in_actor;owner.actor_rollout_wg=Group('actor');owner.ref_policy_wg=Group('ref')
 batch=DataProto.from_dict(tensors={'sample_index':torch.arange(36),'response_mask':torch.ones(36,3,dtype=torch.long),'responses':torch.ones(36,3,dtype=torch.long),'attention_mask':torch.ones(36,6,dtype=torch.long),'input_ids':torch.ones(36,6,dtype=torch.long)})
 result=owner._compute_ref_log_prob(batch)
 assert len(result)==36 and result.batch['ref_log_prob'][:,0].tolist()==list(range(36))
 assert owner.actor_rollout_wg.no_lora if in_actor else not owner.ref_policy_wg.no_lora
 results.append({'branch':'actor-adapter-disabled' if in_actor else 'separate-reference-mesh','real_rows':36,'transport_rows':42,'identity_and_correct_role':True})
rt.left_right_2_no_padding,rt.no_padding_2_padding=original
assert not torch.cuda.is_initialized() and not ray.is_initialized()
print(json.dumps({'passed':2,'failed':0,'skipped':0,'results':results,'old9_scope_unchanged':True,'cuda_initialized':False,'ray_initialized':False,'new_business_runs':0}))
