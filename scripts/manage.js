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
let chats=[], active='', last='', lastOutput='', lastDetail=null, repeat, editChat, resultSeq=0;
const firstState={key:'',label:'',selected:null,preview:null,sourceChats:[]};
const manualState={preview:null};
const aiState={messages:[],selected:new Set(),preview:null,loadedChat:''};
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
function badge(text,cls){
  const el=node('span',text);
  el.className='badge'+(cls?' '+cls:'');
  return el;
}
function card(title,lines,extra){
  const box=node('div','');
  box.className='card result-card';
  const h=node('h3',title);
  box.append(h);
  for(const line of lines||[]){
    if(line==null||line==='')continue;
    box.append(node('p',String(line)));
  }
  if(extra)box.append(extra);
  return box;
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
  $('first-target').textContent=item?`将写入当前资料库：${item.alias}`:'尚未建立资料库，确认后将新建资料库。';
  $('first-alias-label').hidden=!!item;
  $('first-alias').hidden=!!item;
  chats=item?(await api('status',{library:library()})).chats:[];
  const aiChat=$('ai-chat'), previous=aiChat.value;
  aiChat.replaceChildren(...chats.map(row=>new Option(row.name+' · '+row.message_count+' 条',row.chat_id)));
  if(chats.some(row=>row.chat_id===previous))aiChat.value=previous;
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
async function pollTask(id,onTick){
  for(;;){
    const t=await api('task',{id});
    if(onTick)onTick(t);
    if(['running','queued'].includes(t.status)){
      await new Promise(resolve=>setTimeout(resolve,300));
      continue;
    }
    return t;
  }
}
function renderResult(t){
  const box=$('resultCards');
  box.replaceChildren();
  const d=t.detail||{};
  if(!['first-export','manual-export'].includes(d.operation))return;
  if(d.operation==='manual-export'){
    box.append(card('记录范围',[
      '部分记录：手动粘贴/导入的选段；时间、发言人、媒体和消息标识未记录，未作猜测。',
      '不写入资料库，不支持增量合并；重复导入请人工核对。',
      d.output_dir?'输出目录：'+d.output_dir:'',
    ]));
  }
  if(d.write_status==='committed'){
    box.append(card('提交点',[d.operation==='first-export'
      ?'资料库写入已提交；后续独立导出或总览失败/取消不会删除已写入内容。'
      :'独立导出文件已写入；后续总览失败/取消不会删除已写入的会话文件。']));
  }
  const exports=d.exports||[];
  if(exports.length){
    const lines=exports.map(e=>{
      if(e.status==='complete'){
        const files=e.files||{};
        return `${e.chat}：完成 · ${e.message_count} 条 · `+
          [files.txt?'TXT':'',files.json?'JSON':'',files.html?'HTML':'',files.report?'验证报告':''].filter(Boolean).join(' / ');
      }
      return `${e.chat}：${e.status==='cancelled'?'已取消（提交后）':'失败'}${e.reason?' · '+e.reason:''}`;
    });
    box.append(card('单会话文件',lines));
  }else if(d.operation==='first-export'){
    box.append(card('单会话文件',['没有生成可用的单会话文件。']));
  }
  if(d.validation){
    const v=d.validation;
    const lines=[`验证报告：${v.status==='passed'?'通过':v.status==='skipped'?'未生成':'未通过'}${v.file?' · '+v.file:''}`];
    for(const c of v.chats||[])lines.push(`${c.chat}：${c.status==='passed'?'通过':'未通过'}${c.completeness?'（'+c.completeness+'）':''}`);
    box.append(card('验证报告',lines));
  }
  if(d.overview){
    const o=d.overview;
    const lines=[];
    if(o.status==='complete'){
      lines.push(`批次总览：完成 · ${o.chat_count} 个会话 · ${o.message_count} 条消息`);
      lines.push(o.file?'文件：'+o.file:'');
      lines.push('总览只包含本次所选会话，不混入同根目录的其他会话。');
    }else if(o.status==='failed'){
      lines.push('批次总览：失败 · '+(o.reason||'写入失败'));
      lines.push(o.hint||'会话文件与验证报告已保留；可只重建总览，无需重读来源。');
    }else if(o.status==='cancelled'){
      lines.push('批次总览：提交后取消，未生成；已写入的会话文件保留。');
    }else{
      lines.push('批次总览：未生成'+(o.reason?'（'+o.reason+'）':''));
    }
    box.append(card('批次总览',lines));
  }
  if(d.warnings&&d.warnings.length){
    box.append(card('提示',d.warnings.map(w=>typeof w==='string'?w:(w.message||w.code||''))));
  }
  if(d.output_dir){
    box.append(card('明文范围提示',[
      '导出文件、验证报告与总览均为本地明文；复制或分享时请带上整个批次目录（含各会话的 images/ 与媒体目录），并自行确认内容范围。',
    ]));
  }
}
async function watch(id){
  active=id;
  resultSeq+=1;
  $('result').dataset.seq=String(resultSeq);
  $('result').dataset.done='0';
  $('result').hidden=false;
  $('lib').disabled=true;
  for(const el of ['again','open','apply','dismiss','rebuild-overview'])$(el).hidden=true;
  $('cancel').hidden=false;
  $('summary').textContent=$('detail').textContent='';
  $('resultCards').replaceChildren();
  $('stage').textContent='正在处理…';
  $('result').scrollIntoView({block:'nearest'});
  try{
    const t=await pollTask(id,tick=>{
      $('stage').textContent=tick.stage;
      $('progress').value=tick.progress;
    });
    last=id; lastOutput=id; lastDetail=t.detail||null;
    $('summary').textContent=[t.summary,t.confirm?preview(t.detail):'',t.output].filter(Boolean).join('\n');
    $('detail').textContent=JSON.stringify(t.detail,null,2);
    renderResult(t);
    $('apply').hidden=!t.confirm;
    $('again').hidden=t.ok||t.committed||!repeat;
    $('open').hidden=!t.ok||!t.output;
    const overviewFailed=!!(t.detail&&t.detail.overview&&t.detail.overview.status==='failed'&&t.output);
    $('rebuild-overview').hidden=!overviewFailed;
    if(t.ok && !t.confirm)$('filter').value='';
    if(t.detail&&['first-export','manual-export'].includes(t.detail.operation)&&!t.confirm){
      firstState.preview=null; $('first-preview-panel').hidden=true;
      manualState.preview=null; $('manual-preview-panel').hidden=true;
    }
    const pickLib=t.detail?.status==='created'?t.detail.library_id:
      (t.detail?.new_library&&t.detail?.library_id?t.detail.library_id:library());
    await refresh(pickLib);
    $('result').scrollIntoView({block:'nearest'});
  }finally{
    active='';
    $('lib').disabled=false;
    $('cancel').hidden=true;
    $('dismiss').hidden=false;
    $('result').dataset.done='1';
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

/* ---------- 首次导出：已有文件 ---------- */
function renderFirstChats(){
  const box=$('first-chats');
  box.replaceChildren();
  for(const chat of firstState.sourceChats){
    const line=node('label','');
    line.className='check-line';
    const check=document.createElement('input');
    check.type='checkbox';
    check.checked=firstState.selected?firstState.selected.has(chat.folder):true;
    check.onchange=async()=>{
      if(!firstState.selected)firstState.selected=new Set(firstState.sourceChats.map(c=>c.folder));
      if(check.checked)firstState.selected.add(chat.folder); else firstState.selected.delete(chat.folder);
      if(!firstState.selected.size){
        firstState.preview=null; $('first-preview-panel').hidden=true;
        showError(Error('请至少选择一个会话。'));
        return;
      }
      await firstPreview();
    };
    const text=node('span','');
    text.append(node('b',chat.chat),node('small',`${chat.folder} · ${chat.message_count} 条`));
    line.append(check,text);
    if(chat.duplicate_name)line.append(badge('重名，请按目录区分','warn'));
    if(chat.completeness==='partial')line.append(badge('部分记录','warn'));
    if(chat.no_reliable_id_count)line.append(badge('无可靠标识','warn'));
    box.append(line);
  }
}
function renderFirstPreview(){
  const p=firstState.preview;
  if(!p)return;
  const d=p.detail;
  const body=$('first-preview-body');
  body.replaceChildren();
  body.append(node('p',d.new_library?`将新建资料库：${d.alias||'（未命名）'}`:'将写入当前资料库。'));
  body.append(node('p','输出目录：'+d.output_dir));
  body.append(node('p',`磁盘可用 ${size(d.free_bytes)}，预计需要 ${size(d.estimated_bytes)}${d.space_ok?'':'（空间可能不足，请先清理磁盘）'}`));
  const overview=(d.overview_chats||[]).map(c=>`${c.chat}（${c.folder}）`).join('、');
  body.append(node('p','将进入批次总览的会话：'+(overview||'无')));
  for(const chat of d.chats||[]){
    const c=chat.counts||{};
    const media=(chat.media&&chat.media.summary&&chat.media.summary.by_kind)||{};
    let missing=0;
    for(const entry of Object.values(media))missing+=(entry.missing||0)+(entry.failed||0);
    const line=node('p',`${chat.name||chat.username}：新增 ${c.new||0}，重复 ${c.duplicate||0}，冲突 ${c.conflict||0}，疑似重复 ${c.suspected_duplicates||0}`+
      (chat.sources_reused?`，已导入来源 ${chat.sources_reused} 份`:'')+
      (missing?`，缺失/失败媒体 ${missing} 项`:'')+
      (chat.estimated_new_bytes!=null?`，预计新增 ${size(chat.estimated_new_bytes)}`:''));
    line.className='preview-line';
    body.append(line);
  }
  for(const w of d.warnings||[]){
    body.append(node('p','提示：'+(typeof w==='string'?w:(w.message||w.code||''))));
  }
  if(d.notice)body.append(node('p',d.notice));
  $('first-preview-panel').hidden=false;
}
async function firstPreview(){
  if(!firstState.key)return;
  if(firstState.selected&&!firstState.selected.size){
    showError(Error('请至少选择一个会话。'));
    return;
  }
  const lib=library();
  const {id}=await api('first-preview',{
    key:firstState.key,
    chats:firstState.selected?[...firstState.selected]:[],
    library:lib||'',
    alias:lib?'':($('first-alias').value.trim()||'我的微信记录'),
  });
  const t=await pollTask(id);
  if(!t.ok){firstState.preview=null;$('first-preview-panel').hidden=true;showError(Error(t.summary||'预览失败'));return;}
  firstState.preview={taskId:id,detail:t.detail};
  firstState.sourceChats=t.detail.source_chats||[];
  if(firstState.selected===null)firstState.selected=new Set(firstState.sourceChats.map(c=>c.folder));
  renderFirstChats();
  renderFirstPreview();
}
async function firstSelect(demo){
  const {key,label}=await api(demo?'demo':'pick');
  if(!key)return;
  firstState.key=key; firstState.label=label; firstState.selected=null;
  firstState.preview=null; firstState.sourceChats=[];
  $('first-source').textContent=(demo?'合成演示数据：':'已选择：')+label;
  $('first-options').hidden=false;
  $('first-preview-panel').hidden=true;
  await firstPreview();
}

/* ---------- 首次导出：手动选段 ---------- */
function renderManualPreview(){
  const p=manualState.preview;
  if(!p)return;
  const d=p.detail;
  const body=$('manual-preview-body');
  body.replaceChildren();
  body.append(node('p','部分记录：手动粘贴/导入的选段，不写入资料库，不支持增量合并。'));
  body.append(node('p',`会话名称：${d.chat} · ${d.message_count} 条文本`));
  body.append(node('p','输出目录：'+d.output_dir));
  body.append(node('p',`磁盘可用 ${size(d.free_bytes)}，预计需要 ${size(d.estimated_bytes)}${d.space_ok?'':'（空间可能不足，请先清理磁盘）'}`));
  const overview=(d.overview_chats||[]).map(c=>c.chat).join('、');
  body.append(node('p','将进入批次总览的会话：'+(overview||'无')));
  const m=d.missing||{};
  body.append(node('p',`缺失/未记录项：时间未知 ${m.time_unknown||0} 条，发言人未知 ${m.sender_unknown||0} 条，媒体未包含，无可靠消息标识（不猜测、不自动合并）。`));
  for(const w of d.warnings||[])body.append(node('p','提示：'+w));
  if(d.notice)body.append(node('p',d.notice));
  $('manual-preview-panel').hidden=false;
}
async function manualPreview(){
  const text=$('manual-text').value;
  const chat=$('manual-chat').value.trim();
  if(!chat){showError(Error('请填写会话名称。'));return;}
  if(!text.trim()){showError(Error('请先粘贴要导出的文字。'));return;}
  const {id}=await api('manual-preview',{text,chat});
  const t=await pollTask(id);
  if(!t.ok){manualState.preview=null;$('manual-preview-panel').hidden=true;showError(Error(t.summary||'预览失败'));return;}
  manualState.preview={taskId:id,detail:t.detail};
  renderManualPreview();
}

/* ---------- AI 分析（可选，默认关闭） ---------- */
async function aiRefreshStatus(){
  const s=await api('ai-status');
  $('ai-status').textContent=s.configured
    ?`已配置：${s.host} · ${s.model}（密钥仅保存在本机后台进程内存）`
    :'未配置（默认关闭）。';
  if(s.base_url)$('ai-url').value=s.base_url;
  if(s.model)$('ai-model').value=s.model;
  $('ai-key').value='';
}
async function aiInvalidatePreview(){
  if(aiState.preview){
    const id=aiState.preview.preview_id;
    aiState.preview=null;
    try{await api('ai-cancel-preview',{preview_id:id});}catch(_e){}
  }
  $('ai-preview-panel').hidden=true;
}
function renderAiMessages(){
  const box=$('ai-messages');
  box.replaceChildren();
  if(!aiState.messages.length){
    box.append(node('p','选择会话后点击「读取消息」，再勾选要分析的消息。'));
    return;
  }
  for(const m of aiState.messages){
    const line=node('label','');
    line.className='check-line message-line';
    const check=document.createElement('input');
    check.type='checkbox';
    check.checked=aiState.selected.has(m.index);
    check.onchange=async()=>{
      if(check.checked)aiState.selected.add(m.index); else aiState.selected.delete(m.index);
      await aiInvalidatePreview();
    };
    const text=node('span','');
    text.append(node('b',`#${m.index} ${m.sender}`),node('small',m.time||'时间未知'),node('span',m.content));
    line.append(check,text);
    box.append(line);
  }
}
async function aiLoadMessages(){
  if(!library())throw Error('请先选择资料库。');
  const chat=$('ai-chat').value;
  if(!chat)throw Error('请先选择会话。');
  const d=await api('messages',{library:library(),chat});
  aiState.messages=d.messages||[];
  aiState.selected=new Set();
  aiState.loadedChat=chat;
  await aiInvalidatePreview();
  $('ai-result-panel').hidden=true;
  renderAiMessages();
}
async function aiPreview(){
  const selected=aiState.messages.filter(m=>aiState.selected.has(m.index))
    .map(m=>({index:m.index,sender:m.sender,time:m.time,content:m.content}));
  if(!selected.length)throw Error('请先勾选至少一条消息。');
  const mode=$('ai-mode').value;
  const question=$('ai-question').value.trim();
  if(mode==='custom'&&!question)throw Error('请填写自定义问题。');
  const d=await api('ai-preview',{messages:selected,mode,question});
  aiState.preview=d;
  $('ai-preview-meta').textContent=`将发送 ${d.message_count} 条选中消息文字 · 模型 ${d.model} · 目标域名 ${d.host}`;
  $('ai-preview-text').textContent=d.text;
  $('ai-preview-panel').hidden=false;
  $('ai-result-panel').hidden=true;
}
async function aiConfirm(){
  if(!aiState.preview)throw Error('请先生成发送预览。');
  const previewId=aiState.preview.preview_id;
  const d=await api('ai-confirm',{preview_id:previewId});
  aiState.preview=null;
  $('ai-preview-panel').hidden=true;
  $('ai-result-meta').textContent=`模型 ${d.model} · 目标域名 ${d.host} · ${d.message_count} 条选中消息 · 需人工复核`;
  $('ai-result-text').textContent=d.text;
  const extra=$('ai-result-extra');
  extra.replaceChildren();
  if(d.citations&&d.citations.length)extra.append(node('p','有效引用（本次所选序号）：'+d.citations.map(n=>'#'+n).join('、')));
  if(d.invalid_citations&&d.invalid_citations.length)extra.append(node('p','已忽略超出本次所选范围的引用：'+d.invalid_citations.map(n=>'#'+n).join('、')));
  for(const todo of d.todos||[]){
    const line=node('p',`待办：${todo.text} · 负责人：${todo.owner||'待复核（留空）'} · 期限：${todo.due||'待复核（留空）'}`+(todo.citations&&todo.citations.length?' · 引用 '+todo.citations.map(n=>'#'+n).join('、'):''));
    extra.append(line);
  }
  extra.append(node('p',d.notice||'结果由外部服务生成，请人工复核；费用与数据留存由服务商决定。'));
  $('ai-result-panel').hidden=false;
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
    const view=el.dataset.view;
    for(const id of ['home','firstuse','ai','tools','env'])$(id).hidden=view!==id;
    for(const n of document.querySelectorAll('[data-view]'))n.classList.toggle('current',n===el);
    if(view==='ai')aiRefreshStatus().catch(showError);
  });
  for(const el of document.querySelectorAll('[data-page]'))on(el,()=>reader({page:el.dataset.page}));
  for(const el of document.querySelectorAll('[data-run]'))on(el,()=>{
    if(el.dataset.run==='backup'&&!confirm('完整备份将包含当前库的所有消息及已保存媒体，以明文保存在本机。继续？'))return;
    return run(el.dataset.run);
  });
  $('filter').oninput=render;
  $('lib').onchange=()=>{
    repeat=null;$('result').hidden=true;
    firstState.preview=null;$('first-preview-panel').hidden=true;
    refresh().then(()=>{if(firstState.key)return firstPreview()}).catch(showError);
  };
  for(const id of ['first','new'])on($(id),()=>edit(null));
  on($('welcome-first'),()=>document.querySelector('[data-view="firstuse"]').click());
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
  on($('open'),()=>api('open',{id:lastOutput||last}));
  on($('cancel'),()=>api('cancel',{id:active}));
  on($('dismiss'),()=>{$('result').hidden=true});
  on($('rebuild-overview'),async()=>{
    if(!last)return;
    const {id}=await api('rebuild-overview',{id:last});
    const t=await pollTask(id,tick=>{$('stage').textContent=tick.stage;$('progress').value=tick.progress;});
    if(!t.ok){showError(Error(t.summary||'总览重建失败'));return;}
    lastOutput=id;
    if(lastDetail&&lastDetail.overview){
      lastDetail.overview={status:'complete',file:t.detail.overview_file,chat_count:t.detail.chat_count,message_count:t.detail.message_count};
    }
    $('summary').textContent=t.summary;
    renderResult({detail:lastDetail||{}});
    $('rebuild-overview').hidden=true;
    $('open').hidden=false;
  });
  on($('stop'),async()=>{
    $('ai-key').value='';
    await api('stop');
    sessionStorage.clear();
    document.body.replaceChildren(node('main','本机服务已停止。再次使用时请双击启动器。'));
  });
  /* 首次导出 */
  on($('first-pick'),()=>firstSelect(false));
  on($('first-demo'),()=>firstSelect(true));
  on($('first-preview'),firstPreview);
  on($('first-confirm'),async()=>{
    if(!firstState.preview)throw Error('请先生成预览。');
    const {id}=await api('apply',{id:firstState.preview.taskId,library:library()||''});
    firstState.preview=null;$('first-preview-panel').hidden=true;
    await watch(id);
  });
  on($('first-cancel'),()=>{firstState.preview=null;$('first-preview-panel').hidden=true;$('error').textContent='';});
  on($('manual-preview'),manualPreview);
  on($('manual-confirm'),async()=>{
    if(!manualState.preview)throw Error('请先生成预览。');
    const {id}=await api('apply',{id:manualState.preview.taskId,library:''});
    manualState.preview=null;$('manual-preview-panel').hidden=true;
    await watch(id);
  });
  on($('manual-cancel'),()=>{manualState.preview=null;$('manual-preview-panel').hidden=true;$('error').textContent='';});
  /* AI 分析 */
  on($('ai-save'),async()=>{
    const base_url=$('ai-url').value.trim(), model=$('ai-model').value.trim(), api_key=$('ai-key').value;
    await api('ai-configure',{base_url,model,api_key});
    $('ai-key').value='';
    await aiInvalidatePreview();
    await aiRefreshStatus();
    $('ai-test-result').textContent='配置已保存（密钥仅保留在本机后台进程内存）。';
  });
  on($('ai-test'),async()=>{
    $('ai-test-result').textContent='正在测试连接（只发送固定示例，不含聊天）…';
    try{
      const r=await api('ai-test');
      $('ai-test-result').textContent='连接成功：'+(r.reply||r.message||'');
    }catch(e){
      $('ai-test-result').textContent='';
      throw e;
    }
  });
  on($('ai-clear'),async()=>{
    await api('ai-clear');
    $('ai-key').value='';$('ai-url').value='';$('ai-model').value='';
    await aiInvalidatePreview();
    $('ai-result-panel').hidden=true;
    $('ai-test-result').textContent='已清除配置与内存中的密钥。';
    await aiRefreshStatus();
  });
  on($('ai-load'),aiLoadMessages);
  on($('ai-preview'),aiPreview);
  on($('ai-confirm'),aiConfirm);
  on($('ai-cancel'),async()=>{await aiInvalidatePreview();});
  $('ai-mode').onchange=()=>{aiInvalidatePreview().catch(showError)};
  $('ai-question').oninput=()=>{if(aiState.preview)aiInvalidatePreview().catch(showError)};
  $('ai-chat').onchange=()=>{
    aiState.messages=[];aiState.selected=new Set();aiState.loadedChat='';
    renderAiMessages();
    aiInvalidatePreview().catch(showError);
  };
  const {tasks}=await api('active');
  if(tasks.length)await watch(tasks[0].id);else await refresh();
  renderAiMessages();
}
start().catch(showError);
