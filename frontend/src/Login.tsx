import React, {useState} from 'react';
import {Github, Layers} from 'lucide-react';
import {useStore} from './store';
import {Button, Notice} from './ui';

export function Login() {
  const {capabilities, capabilityError, setToken} = useStore();
  const [token, enterToken] = useState('');
  const failed = new URLSearchParams(location.search).has('login_error');
  return <main className="login-page"><section className="login-card">
    <div className="login-brand"><Layers size={30}/> UEnv</div>
    <h1>欢迎使用 UEnv</h1><p>登录后管理环境，运行评测与训练任务。</p>
    {failed && <Notice tone="red">GitHub 登录未完成，请重试。</Notice>}
    {capabilityError && <Notice tone="red">{capabilityError}</Notice>}
    {capabilities?.github_login ? <a className="github-login" href="/api/auth/github/start"><Github size={24}/> Continue with GitHub</a>
      : <div className="github-login unavailable"><Github size={24}/> GitHub 登录暂不可用</div>}
    <p className="login-note">首次登录会自动创建你的个人工作空间。</p>
    <details><summary>使用访问令牌</summary><label>访问令牌<input type="password" autoComplete="off" value={token} onChange={e=>enterToken(e.target.value)}/></label>
      <Button disabled={!token.trim()} onClick={()=>{setToken(token);enterToken('');}}>登录</Button>
    </details>
  </section></main>;
}
