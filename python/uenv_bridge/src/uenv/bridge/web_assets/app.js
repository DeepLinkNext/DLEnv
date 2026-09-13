'use strict';
const el = id => document.getElementById(id);
let nextOffset = 0, currentRun = null, resultCursor = 0, trace = null;
async function api(path, body) {
  const token = el('token').value.trim();
  if (!token) throw new Error('请填写访问令牌');
  const response = await fetch(path, {method: body === undefined ? 'GET' : 'POST',
    headers: {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
    body: body === undefined ? undefined : JSON.stringify(body)});
  const text = await response.text();
  if (!response.ok) throw new Error('请求失败（' + response.status + '）：' + text);
  return text ? JSON.parse(text) : null;
}
function action(id, fn) { el(id).onclick = async () => {
  const button = el(id); button.disabled = true; el('message').textContent = '';
  try { await fn(); } catch (error) { el('message').textContent = error.message; }
  finally { button.disabled = false; }
}; }
function pretty(value) { return JSON.stringify(value, null, 2); }
async function list(offset = 0) {
  const page = await api('/api/runs?limit=25&offset=' + offset);
  if (!offset) el('runs').replaceChildren();
  for (const run of page.runs) {
    const row = document.createElement('div'); row.className = 'run';
    const button = document.createElement('button'); button.textContent = run.run_id;
    button.onclick = async () => {try {await show(run.run_id);} catch(e) {el('message').textContent=e.message;}};
    const summary = document.createElement('span');
    summary.textContent = run.counts.map(x => x.state + ': ' + x.episode_count).join(' · ');
    row.append(button, summary); el('runs').append(row);
  }
  nextOffset = page.next_offset; el('more').hidden = nextOffset === undefined;
}
async function results(reset) {
  if (reset) { resultCursor = 0; el('results').replaceChildren(); }
  const events = await api('/api/runs/' + encodeURIComponent(currentRun) + '/results?limit=25&after_sequence=' + resultCursor);
  for (const event of events) {
    resultCursor = event.sequence;
    const result = event.result;
    const row = document.createElement('div'); row.className = 'result';
    const pre = document.createElement('pre'); pre.textContent = pretty(result);
    row.append(pre);
    if (result.trajectory_ref) {
      const button = document.createElement('button'); button.textContent = '读取轨迹';
      button.onclick = async () => {
        button.disabled = true;
        try { trace = await api('/api/trajectory', {result}); el('trace-section').hidden=false; el('trace').textContent=pretty(trace); }
        catch(e) {el('message').textContent=e.message;} finally {button.disabled=false;}
      }; row.append(button);
    }
    el('results').append(row);
  }
  el('more-results').hidden = events.length < 25;
}
async function show(id) {
  currentRun=id; el('detail').hidden=false; el('trace-section').hidden=true;
  el('status').textContent=pretty(await api('/api/runs/' + encodeURIComponent(id)));
  await results(true);
}
action('submit', async () => {
  const samples = el('samples').value.split(/\r?\n/).filter(x=>x.trim()).map((x,i)=>{
    try {return JSON.parse(x);} catch(e) {throw new Error('样本第 ' + (i+1) + ' 行不是有效 JSON');}
  });
  const receipt = await api('/api/runs', {run:el('run').value,samples});
  el('message').textContent='提交成功：' + pretty(receipt); await list();
});
action('refresh', () => list());
action('more', () => list(nextOffset));
action('refresh-detail', () => show(currentRun));
action('more-results', () => results(false));
action('cancel', async () => {
  if (confirm('取消当前运行中尚未完成的任务？')) {
    await api('/api/runs/' + encodeURIComponent(currentRun) + '/cancel', {});
    await show(currentRun);
  }
});
action('download', async () => {
  if (!trace) return;
  const url=URL.createObjectURL(new Blob([pretty(trace)],{type:'application/json'}));
  const link=document.createElement('a'); link.href=url; link.download='trajectory.json'; link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
});
el('token').oninput=()=>{currentRun=null;trace=null;el('runs').replaceChildren();el('detail').hidden=true;el('trace-section').hidden=true;el('message').textContent='';};
