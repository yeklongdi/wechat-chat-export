'use strict';
const $ = id => document.getElementById(id);
async function request(path, key, data) {
  const response = await fetch(path, {method:'POST', headers:{
    'Content-Type':'application/json','X-Session':key || ''
  }, body: JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) throw Error(value.error || '访问已过期，请重新双击启动器。');
  return value;
}
function api(action, data={}) {
  return request('/api',sessionStorage.getItem('session'),{action,...data});
}
async function login(){
  const ticket = location.hash.slice(1);
  history.replaceState(null,'','/');
  if(ticket) sessionStorage.setItem('session',(await request('/session',ticket,{})).session);
}
let chats=[], active='', last='', repeat, editChat;
const library=()=>$('lib').value;
function showError(e){
  $('error').textContent=e.message;
  $('error').scrollIntoView({block:'nearest'});
}
function on(el,fn){
  el.onclick=async()=>{
    $('error').textContent='';
    try{await fn()}catch(e){showError(e)}
  };
}
function node(tag,text){
  const el=document.createElement(tag);
  el.textContent=text;
  return el;
}
function button(text,fn){
  const el=node('button',text);
  on(el,fn);
  return el;
}
function size(bytes){
  return bytes>1048576 ? (bytes/1048576).toFixed(1)+' MB' : Math.ceil(bytes/1024)+' KB';
}
async function reader(params){
  const {url}=await api('reader',{library:library(),...params});
  window.open(url,'_blank','noopener,noreferrer');
}
function render(){
  const list=$('chats');
  list.replaceChildren();
  for(const row of chats){
    const chat=row.chat_id;
    const meta=[row.category?.name,...row.tags.map(t=>t.name)].filter(Boolean).join(' · ');
    if(!(row.name+' '+meta).toLowerCase().includes($('filter').value.trim().toLowerCase())) continue;
    const line=node('div','');
    line.className='line';
    const text=node('div','');
    text.append(node('b',row.name),node('small',`${row.message_count} 条消息${meta?' · '+meta:''}`));
    line.append(text,button('阅读',()=>reader({chat})),button('分类与标签',()=>edit(row)),
      button('重建网页',()=>run('rebuild-page',{chat})),
      button('导出',()=>{
        if(!confirm('将导出本会话的 TXT、JSON、HTML、图片及可用媒体原件。文件为明文，可能占用较大空间。继续？'))return;
        return run('export',{chat,media:true});
      }));
    list.append(line);
  }
  if(!list.children.length)list.append(node('p',chats.length?'没有匹配的会话。':'选择导出文件夹，或用 6 条演示消息体验导入。'));
}
async function refresh(selected=library()){
  const {libraries}=await api('libraries');
  $('lib').replaceChildren(...libraries.map(x=>new Option((x.restored?'恢复副本 · ':'')+x.alias+' · '+x.id.slice(0,8),x.id)));
  if(libraries.some(x=>x.id===selected))$('lib').value=selected;
  const item=libraries.find(x=>x.id===library());
  $('welcome').hidden=!!item;
  $('actions').hidden=!item;
  $('import').hidden=!item;
  for(const el of document.querySelectorAll('[data-page],[data-run]'))el.disabled=!item;
  $('counts').textContent=item?`${item.chats} 个会话 · ${item.messages} 条消息`:'还没有资料库';
  chats=item?(await api('status',{library:library()})).chats:[];
  render();
}
function preview(result){
  const lines=[];
  for(const input of result.inputs || []){
    lines.push(`${input.chat} · ${input.message_count} 条 · ${input.range_start} 至 ${input.range_end}（结束时间不含）`);
  }
  for(const chat of result.chats || []){
    const c=chat.counts;
    if(c)lines.push(`${chat.name || chat.chat}：新增 ${c.new}，重复 ${c.duplicate}，冲突 ${c.conflict}，疑似重复 ${c.suspected_duplicates}`);
    if(chat.estimated_new_bytes!=null)lines.push(`预计新增 ${size(chat.estimated_new_bytes)}`);
  }
  return lines.join('\n');
}
async function watch(id){
  active=id;
  $('result').hidden=false;
  $('lib').disabled=true;
  for(const el of ['again','open','apply','dismiss'])$(el).hidden=true;
  $('cancel').hidden=false;
  $('summary').textContent=$('detail').textContent='';
  $('stage').textContent='正在处理…';
  $('result').scrollIntoView({block:'nearest'});
  try{
    for(;;){
      const t=await api('task',{id});
      $('stage').textContent=t.stage;
      $('progress').value=t.progress;
      if(['running','queued'].includes(t.status)){
        await new Promise(resolve=>setTimeout(resolve,300));
        continue;
      }
      last=id;
      $('summary').textContent=[t.summary,t.confirm?preview(t.detail):'',t.output].filter(Boolean).join('\n');
      $('detail').textContent=JSON.stringify(t.detail,null,2);
      $('apply').hidden=!t.confirm;
      $('again').hidden=t.ok||t.committed||!repeat;
      $('open').hidden=!t.ok||!t.output;
      if(t.ok && !t.confirm)$('filter').value='';
      await refresh(t.detail?.status==='created'?t.detail.library_id:library());
      $('result').scrollIntoView({block:'nearest'});
      return;
    }
  }finally{
    active='';
    $('lib').disabled=false;
    $('cancel').hidden=true;
    $('dismiss').hidden=false;
  }
}
async function run(action,params={}){
  if(active)throw Error('请先完成当前任务。');
  const lib=library();
  const {id}=await api(action,{library:lib,...params});
  if(action!=='apply')repeat=()=>run(action,params);
  await watch(id);
}
async function pick(action,demo=false){
  const {key,label}=await api(demo?'demo':'pick');
  if(!key)return;
  if(action==='restore'&&!confirm(`从「${label}」恢复到新目录？不会覆盖现有资料库。`))return;
  return run(action,{key});
}
function edit(row){
  editChat=row;
  $('editTitle').textContent=row?row.name:'新建资料库';
  $('operation').hidden=!row;
  $('operation').selectedIndex=0;
  $('name').value='';
  $('name').hidden=false;
  $('hint').textContent=row?'新建后，请选择设置分类或添加标签来关联这个会话。':'不同微信账号请使用独立资料库。';
  $('edit').showModal();
  $('name').focus();
}
async function start(){
  await login();
  const report=await api('diagnostics');
  $('version').textContent='v'+report.version;
  const labels={templates:'网页资源',sqlite:'SQLite',writable:'数据目录可写',fts:'全文检索',chrome:'Chrome',ffmpeg:'FFmpeg（可选）',ffprobe:'FFprobe（可选）'};
  for(const [key,ok] of Object.entries({...report.checks,...report.optional})){
    const line=node('div',labels[key]); line.className='line';
    line.append(node('b',ok?'就绪':'未就绪')); $('checks').append(line);
  }
  $('checks').append(node('p','启动时数据盘可用空间：'+size(report.free)));
  for(const el of document.querySelectorAll('[data-view]'))on(el,()=>{
    for(const id of ['home','tools','env'])$(id).hidden=el.dataset.view!==id;
    for(const n of document.querySelectorAll('[data-view]'))n.classList.toggle('current',n===el);
  });
  for(const el of document.querySelectorAll('[data-page]'))on(el,()=>reader({page:el.dataset.page}));
  for(const el of document.querySelectorAll('[data-run]'))on(el,()=>{
    if(el.dataset.run==='backup'&&!confirm('完整备份将包含当前库的所有消息及已保存媒体，以明文保存在本机。继续？'))return;
    return run(el.dataset.run);
  });
  $('filter').oninput=render;
  $('lib').onchange=()=>{repeat=null;$('result').hidden=true;refresh().catch(showError)};
  for(const id of ['first','new'])on($(id),()=>edit(null));
  $('operation').onchange=()=>{$('name').hidden=$('operation').value==='category:clear'};
  on($('close'),()=>$('edit').close());
  on($('save'),()=>{
    const [action,mode]=$('operation').value.split(':');
    const name=$('name').value.trim();
    if(!$('name').hidden&&!name){$('name').focus();return}
    $('edit').close();
    return editChat?run(action,{mode,name,chat:editChat.chat_id}):run('init',{name});
  });
  on($('import'),()=>pick('import'));
  on($('demo'),()=>pick('import',true));
  on($('restore'),()=>pick('restore'));
  on($('retry'),()=>pick('retry-media'));
  on($('apply'),()=>run('apply',{id:last}));
  on($('again'),()=>repeat());
  on($('open'),()=>api('open',{id:last}));
  on($('cancel'),()=>api('cancel',{id:active}));
  on($('dismiss'),()=>{$('result').hidden=true});
  on($('stop'),async()=>{
    await api('stop');
    sessionStorage.clear();
    document.body.replaceChildren(node('main','本机服务已停止。再次使用时请双击启动器。'));
  });
  const {tasks}=await api('active');
  if(tasks.length)await watch(tasks[0].id);else await refresh();
}
start().catch(showError);
