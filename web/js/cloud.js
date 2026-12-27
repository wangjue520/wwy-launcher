/* 仙宫云模式，保留原来页面的本地功能，跨端操作明确显示目标。 */
(function(){
  "use strict";
  const App=window.App, el=id=>document.getElementById("x-"+id);
  const names={comfy:"ComfyUI",webui:"Forge Neo",trainer:"WWY 训练器"};
  const states={running:"运行中",shutdown:"已关机",stopped:"已关机",booting:"开机中",deploying:"部署中",shutting_down:"关机中",shutdown_backing_up:"正在备份数据",freeze:"已冻结"};
  const presets=[
    ["","其他作者 · 粘贴链接或 ID"],
    ["adf6f508-73f4-452e-8457-38af32788b2e","WWY ComfyUI"],
    ["9463d4ca-2f86-45cf-b0a3-a81ba6f3b27c","凤希 AI · ComfyUI 创作体系"],
    ["b4be23a3-0ce2-41ce-b06e-e9211ca1b31d","基森 · ComfyUI TouchDesigner"],
    ["de2afed6-3a25-4fcd-87f8-11f537a322d2","Pix 工作室 · 短剧、电商与数字人"]
  ];
  const trainer="388441ef-ed9a-44ce-9b08-6109e1b79885";
  let enabled=false, tried=false, items=[], images=[], online=false, status="";
  const iid=()=>el("instance").value;
  /* 多实例并发：每台实例（和「部署」）各有一个任务，互不阻塞。键 = 实例 ID 或 "deploy"；账号级操作没有键 */
  const tasks=new Map();
  const taskKey=(op,params)=>params?.iid||(op==="deploy"?"deploy":"");
  const busyFor=id=>!!id&&tasks.has(id);
  const taskText=id=>tasks.get(id)?.status||"";
  // 顶部进度栏跟谁：先看当前实例，再看正在部署的，最后是别的实例
  const navTask=()=>busyFor(iid())?iid():tasks.has("deploy")?"deploy":[...tasks.keys()][0]||"";
  const shortName=id=>{const i=items.find(row=>row.id===id);return id==="deploy"?"部署":i?title(i)+" · "+id.slice(-5):id.slice(-5);};
  const current=()=>items.find(i=>i.id===iid());
  const label=()=>current() ? title(current())+" · "+iid().slice(-5) : "未选实例";
  const opts=()=>({iid:iid(),kind:el("kind").value,root:el("root").value,port:el("port").value,models:el("models-dir").value,output:el("output-dir").value,
      flags:Array.from(el("flags").querySelectorAll(":checked"),b=>b.value)});
  const select=(id,rows)=>el(id).replaceChildren(...rows.map(([k,v])=>new Option(v,k)));
  const on=(id,fn)=>el(id).addEventListener("click",fn);
  const change=(id,fn)=>el(id).addEventListener("change",fn);
  const fail=msg=>App.toast(msg,"error",7500);

  const page=n=>document.getElementById("page-"+n);
  const mount=(parent,markup)=>parent.insertAdjacentHTML("beforeend",markup);
  const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const kindOf=i=>i?.profile?.kind||i?.hint||"";
  const kindName=i=>names[kindOf(i)]||(i?.hint==="other_trainer"?"旧训练器":"自动识别");
  const isOn=i=>i?.status==="running";
  // ---- 账户余额和还能用多久：按正在计费的实例（运行中的单价 + 关机保留磁盘的单价）算 ----
  let balance=null, balanceAt=0, balanceBusy=false;
  const money=v=>"¥"+(Math.round(v*100)/100).toFixed(2);
  function lasts(hours){
    if(hours>=48){const d=Math.floor(hours/24);return `${d} 天 ${Math.floor(hours-d*24)} 小时`;}
    if(hours>=1){const h=Math.floor(hours);return `${h} 小时 ${Math.floor((hours-h)*60)} 分`;}
    return `${Math.max(0,Math.floor(hours*60))} 分钟`;
  }
  function showBalance(){
    const side=document.getElementById("x-balance"), main=document.getElementById("x-balance-main");
    if(!side||!main)return;
    const known=online&&balance!=null;
    side.hidden=main.hidden=!known;
    if(!known)return;
    const rate=items.reduce((sum,i)=>sum+(isOn(i)?(+i.price_per_hour||0):(i.retain?(+i.retain_price||0):0)),0);
    const running=items.some(isOn), price=+current()?.price_per_hour||0;
    let short, full, low=balance<=0;
    if(running&&rate>0){
      const hours=Math.max(0,balance)/rate;
      low=hours<2;
      short=`余额 ${money(balance)} · 还能用 ${lasts(hours)}`;
      full=`账户余额 ${money(balance)} · 现在每小时扣 ${money(rate)} · 还能用约 ${lasts(hours)}`;
    }else{
      short=`余额 ${money(balance)}`;
      full=price>0&&balance>0?`账户余额 ${money(balance)} · 没有实例在运行 · 开这台能用约 ${lasts(balance/price)}`
                             :`账户余额 ${money(balance)} · 没有实例在运行`;
    }
    side.textContent=short;side.title=full;main.textContent=full;
    side.classList.toggle("low",low);main.classList.toggle("low",low);
  }
  async function loadBalance(force=false){
    if(!enabled||!online||balanceBusy||document.hidden||(!force&&Date.now()-balanceAt<60000))return;
    balanceBusy=true;balanceAt=Date.now();
    try{
      const r=await App.api.cloud_request("balance",{});
      if(r?.ok&&typeof r.balance==="number")balance=r.balance;
    }catch(e){}
    balanceBusy=false;
    showBalance();
  }
  const title=i=>i?.alias||i?.image_name||i?.name||("实例 "+(i?.id||"").slice(-5));
  const stateText=i=>isOn(i)?(i.connected?"通道已连接":"实例已开机"):states[i?.status]||i?.status||"未连接";
  const cloudOp=(op,extra={},quiet=false)=>call(op,{...opts(),...extra},quiet);
  const goPage=n=>App.showPage?.(n);
  let cfgSupported=null,cfgCmd={},cfgRestart="";
  let lastKey="",syncTimer=0,syncGeneration=0,syncText="",lastStatus="",targetSerial=0;
  let modelSource="cloud",syncEnabled=true,mirror={webui:true,comfy:false,trainer:true},relay="auto",finishing=new Map();
  let refreshPending=false, refreshEpoch=0, lastRefresh=0, lastAttempt=0, refreshError="";
  const refreshPages=["instances","launch","versions","deploy"];
  function refreshStatus(){
    const stamp=lastRefresh?"上次刷新 "+new Date(lastRefresh).toLocaleTimeString("zh-CN",{hour12:false}):"";
    const message=refreshPending?"正在刷新…":[refreshError,stamp].filter(Boolean).join(" · ");
    for(const n of document.querySelectorAll(".x-refresh-time"))n.textContent=message;
    for(const b of document.querySelectorAll("[data-x-refresh]")){
      b.disabled=refreshPending||!online;
      b.setAttribute("aria-busy",String(refreshPending));
    }
  }
  function canAutoRefresh(){
    return enabled&&online&&!document.hidden&&["instances","launch"].includes(App.currentPage)
      &&el("auto-refresh").checked&&document.getElementById("modal-mask")?.hidden;
  }
  async function refreshInventory(manual=true){
    if(!enabled||!online||refreshPending)return;
    const epoch=refreshEpoch;
    lastAttempt=Date.now();refreshPending=true;refreshStatus();
    try{
      const r=await App.api.cloud_request("refresh",{});
      if(epoch!==refreshEpoch||!enabled||!online||(!manual&&!canAutoRefresh()))return;
      if(!r?.ok||!r.login||!Array.isArray(r.items)||!Array.isArray(r.images))throw Error(r?.error||"未收到有效的实例列表");
      if(manual||JSON.stringify([items,images,favorites,inventoryWarning])!==JSON.stringify([r.items,r.images,r.favorites||{},r.warning||""])){
        render(r,iid(),true);
      }else lastRefresh=Date.now();
      refreshError=r.warning?"部分信息未更新":"";
      if(manual)App.toast(r.warning||"已刷新 "+r.items.length+" 台实例、"+r.images.length+" 个私有镜像",r.warning?"error":"ok",3500);
    }catch(e){
      if(epoch!==refreshEpoch)return;
      refreshError="刷新失败，已保留上次结果";
      if(manual)fail(e.message||refreshError);
    }finally{refreshPending=false;refreshStatus();}
  }
  function wireRefresh(){
    for(const b of document.querySelectorAll("[data-x-refresh]"))b.onclick=()=>refreshInventory();
    const toggle=el("auto-refresh");
    try{toggle.checked=localStorage.getItem("wwy-xgc-auto-refresh")!=="off";}catch(e){}
    const tick=()=>{
      if(canAutoRefresh()&&Date.now()-Math.max(lastRefresh,lastAttempt)>=30000)refreshInventory(false);
    };
    toggle.onchange=()=>{
      try{localStorage.setItem("wwy-xgc-auto-refresh",toggle.checked?"on":"off");}catch(e){}
      tick();
    };
    window.addEventListener("keydown",e=>{
      if(e.key!=="F5"||!enabled||!online||!refreshPages.includes(App.currentPage)||e.ctrlKey||e.shiftKey)return;
      e.preventDefault();
      if(!e.repeat&&document.getElementById("modal-mask")?.hidden)refreshInventory();
    });
    window.addEventListener("focus",tick);
    document.addEventListener("visibilitychange",tick);
    setInterval(tick,2000);
    setInterval(()=>loadBalance(),10000);       // 自己限流：一分钟问一次
    window.addEventListener("focus",()=>loadBalance());
  }

  function writeLog(text){
    if(!text||text===lastStatus)return;
    lastStatus=text;
    const log=el("terminal");
    log.textContent=(log.textContent+"["+new Date().toLocaleTimeString()+"] "+text+"\n").slice(-24000);
    log.scrollTop=log.scrollHeight;
  }
  function updateSync(text){
    syncText=text;
    el("manager-sync").textContent=text;el("sync-label").textContent=text;el("sync-status").textContent=text;
  }
  /* 输出同步由后端负责：所有在运行的实例一起实时同步，换实例、切回本地都不停。这里只显示当前实例的同步状态 */
  let syncStates={}, savedCurrent="";
  function resetSync(){
    if(finishing.has(iid()))return;
    const i=current();
    if(enabled&&online&&isOn(i)&&syncEnabled&&!names[kindOf(i)]){updateSync("请先识别应用类型");return;}
    if(!enabled||!online||!isOn(i)||!syncEnabled){updateSync(!syncEnabled?"自动同步已关闭":"未运行 · 显示已同步的输出");return;}
    updateSync(syncStates[i.id]?.text||"实时同步中");
  }
  // 同一个事件只能有一个监听者，监听在输出管理页，由它转过来
  function syncEvent(e){
    if(!e?.iid)return;
    syncStates[e.iid]={state:e.state,text:e.text||""};
    if(e.iid===iid())resetSync();
  }
  async function finishOutputs(target){
    clearTimeout(syncTimer);++syncGeneration;
    const job={abort:false};finishing.set(target.iid,job);     // 每台实例各算各的：取消排队不能把另一台的关机取消掉
    let offset=0,timeout;
    const end=Date.now()+30000;
    notice("关机前正在核对新输出…");
    try{
      do{
        const r=await Promise.race([
          App.api.cloud_request("background_sync",{...target,offset}),
          new Promise(resolve=>{timeout=setTimeout(()=>resolve(null),Math.max(1,end-Date.now()));})
        ]);
        clearTimeout(timeout);
        if(job.abort)return "abort";
        if(r?.copied)App.pages.outputs?.cloudChanged?.();
        if(r?.ok&&!r.more&&!r.pending)return true;
        if(!r?.ok&&!r?.busy)break;
        offset=r.offset||0;
        if(r.busy||r.pending)await new Promise(resolve=>setTimeout(resolve,1000));
      }while(!job.abort&&Date.now()<end);
    }catch(e){}finally{clearTimeout(timeout);finishing.delete(target.iid);}
    return job.abort?"abort":false;
  }
  function statePill(i){
    if(i&&busyFor(i.id))return `<span class="status-pill" data-state="starting" title="${esc(taskText(i.id))}"><span class="dot"></span>处理中</span>`;
    return `<span class="status-pill" data-state="${isOn(i)?"ready":i&&["booting","deploying"].includes(i.status)?"starting":"idle"}"><span class="dot"></span>${esc(stateText(i))}</span>`;
  }
  function cards(){
    const html=items.map(i=>{
      const active=i===current(), running=isOn(i), locked=busyFor(i.id)||["shutdown_backing_up","shutting_down"].includes(i.status);
      return `<div class="inst-card${active?" active":""}" data-target="${esc(i.id)}">
        <div class="ic-head"><span class="ic-kind" data-kind="${kindOf(i)==="comfy"?"comfyui":"webui"}">${esc(kindName(i))}</span><b class="ic-name" title="${esc(title(i))}">${esc(title(i))}</b>${active?'<em class="ic-cur">当前</em>':""}</div>
        <div class="ic-root">${esc(i.gpu_model)} · ${esc(i.id.slice(-5))} · ${running?"":"开机 "}¥${esc(i.price_per_hour??"—")}/时</div>
        ${busyFor(i.id)?`<div class="ic-root x-task">${esc(taskText(i.id))}</div>`:""}
        <div class="ic-foot">${statePill(i)}<span class="ic-btns">
        ${locked||i.hint==="other_trainer"?"":running?'<button class="btn btn-xs" data-xact="open">打开</button>':'<button class="btn btn-xs btn-primary" data-xact="open">启动</button>'}
        ${running&&!busyFor(i.id)&&names[kindOf(i)]?'<button class="btn btn-xs" data-xact="restart" title="只重启应用，不关机">重启</button>':""}
        ${running&&!busyFor(i.id)?'<button class="btn btn-xs" data-xact="release">停止</button>':""}
        ${active?"":'<button class="btn btn-xs" data-xact="switch">设为当前</button>'}</span></div></div>`;
    }).join("");
    el("cards").innerHTML=html;
    manager();versionCards();
  }
  let favorites={}, inventoryWarning="", remembered=false;
  const gpu=i=>[i.gpu_model,i.gpu_used>1?"× "+i.gpu_used:""].filter(Boolean).join(" ");
  const fmtSize=n=>Number(n)>0?App.fmtBytes(Number(n)):"";
  const choice=i=>title(i)+" · "+gpu(i)+" · "+i.id.slice(-5)+" · "+stateText(i);
  function community(){
    const choices=new Map(presets);
    for(const i of items){
      if(i.image_type==="community"&&kindOf(i)==="comfy"&&i.image_id&&!choices.has(i.image_id))
        choices.set(i.image_id,i.image_name||i.name||("已用镜像 "+i.image_id.slice(-8)));
    }
    for(const [id,name] of Object.entries(favorites))choices.set(id,name);
    return [...choices];
  }
  function manager(){
    const list=el("manage");
    const count=items.filter(isOn).length;
    el("counts").textContent=items.length+" 台实例　·　"+count+" 台运行中　·　"+images.length+" 个私有镜像";
    el("inventory-warning").textContent=inventoryWarning;
    el("inventory-warning").hidden=!inventoryWarning;
    list.innerHTML=items.map(i=>{
      const active=i===current(), k=kindOf(i), old=k==="other_trainer", running=isOn(i);
      const off=["stopped","shutdown"].includes(i.status), p=i.profile||{};
      const resources=[gpu(i), i.cpu_core_count?i.cpu_core_count+" 核":"", fmtSize(i.memory_size)?fmtSize(i.memory_size)+" 内存":"",
        i.system_disk_size?"系统盘 "+fmtSize(i.system_disk_size):"",i.data_disk_size?"数据盘 "+fmtSize(i.data_disk_size):"",i.data_center_name].filter(Boolean);
      const prices=[i.price_per_hour!=null?(running?"运行 ":"开机参考 ")+"¥"+i.price_per_hour+"/时":"",
         off&&i.retain&&i.retain_price!=null?"保留磁盘 ¥"+i.retain_price+"/时":""].filter(Boolean);
      const act=(a,t,main=false)=>`<button class="btn btn-sm${main?" btn-primary":""}" data-xact="${a}">${t}</button>`;
      const img=i.image_name||i.image_id||"镜像未命名";
      return `<article class="card inst-row x-machine${active?" active":""}" data-target="${esc(i.id)}">
        <div class="ir-grid"><span class="ic-kind" data-kind="${k==="comfy"?"comfyui":"webui"}">${esc(kindName(i))}</span>
          <b class="x-title-full">${esc(title(i))}</b>${statePill(i)}
          ${active?'<em class="ic-cur">当前实例</em>':act("switch","设为当前")}</div>
        <div class="x-spec">${esc(resources.join("　·　"))}</div>
        <div class="x-spec x-rate">${esc(prices.join("　·　"))}</div>
        <div class="x-fields-mini">
          <span>实例 ID</span><span class="x-ident">${esc(i.id)}</span>
          <span>镜像</span><span title="${esc(i.image_id)}">${esc(img)}</span>
          ${old?"":`<span>根目录</span><span>${esc(p.root||"自动检测")}</span>
          <span>端口</span><span>${esc(p.port||"自动检测")}</span>
          <span>同步到</span><span class="x-sync-path" title="${esc(i.sync_folder||i.sync_default||"")}">${esc(i.sync_folder||(k==="trainer"&&i.sync_default)||"默认文件夹")}</span>`}
        </div>
        <div class="action-row">${old?act("trainer","部署指定训练器…",true):off?act("open","启动",true):running?act("open","打开",true):""}
          ${running&&names[k]?act("restart","重启应用"):""}${running?act("release","停止"):""}${off&&i.retain&&!old?act("swap-gpu","换显卡"):""}${act("edit",old?"改名":"编辑实例")}
          ${old?"":act("settings","高级选项")+act("versions","版本管理…")}</div>
        ${old?'<div class="hint">此镜像与指定的 WWY 训练器不同，未开放启动。</div>':`<div class="action-row x-shortcuts">
          ${act("outputs","输出管理")}${act("models","模型管理")}${act("civitai","模型下载")}
          ${k==="trainer"?"":act("extensions","插件管理")}${running?act("inspect","检测环境"):""}${act("sync-folder","同步文件夹…")}${running&&k==="comfy"?act("bridge-install","安装桥接插件…"):""}${running?`<span class="x-pages">${act("xgcos","仙宫云 OS")}${act("jupyter","Jupyter")}</span>`:""}</div>`}
      </article>`;
    }).join("")||'<div class="hint">账号暂时没有实例，可以从下面的镜像创建。</div>';
    library();
  }
  async function editInstance(i){
    const k=kindOf(i), p=i.profile||{}, canEdit=!!names[k];
    let alias,root,port;
    const content=`<div class="x-edit-fields">
      <label>启动器中的名称<input id="x-alias" type="text" maxlength="90" value="${esc(i.alias)}" placeholder="${esc(i.image_name||i.name||i.id)}"></label>
      ${canEdit?`<label>根目录<input type="text" id="x-edit-root" value="${esc(p.root)}" placeholder="留空自动检测，或填写 Linux 绝对路径"></label>
      <label>端口<input type="text" id="x-edit-port" inputmode="numeric" value="${esc(p.port||"")}" placeholder="留空自动检测"></label>`:
       k==="other_trainer"?"":"<div class='hint'>请先在高级选项确认应用类型，再设置目录和端口。</div>"}
      <div class="hint">名称仅在启动器内显示。${remembered?"":"未勾选加密记住，修改只在本次登录有效。"}</div></div>`;
    const answer=await App.modal("编辑实例 · "+i.id.slice(-5),content,[{id:"save",label:"保存",kind:"primary"},{id:"cancel",label:"取消"}],{
      onClose:()=>{alias=el("alias").value.trim();root=el("edit-root")?.value.trim();port=el("edit-port")?.value.trim();}
    });
    if(answer!=="save"||!enabled||!online||!items.includes(i))return;
    if(canEdit&&(root!==(p.root||"")||port!==String(p.port||""))){
      const r=await call("save_options",{iid:i.id,kind:k,root,port,flags:p.flags||[],models:p.paths?.models||"",output:p.paths?.output||"",keep_current:true});
      if(!r?.ok)return;
      i.profile=r.profile;
      if(current()===i)choose();
    }
    if(alias!==(i.alias||"")){
      const r=await call("alias",{iid:i.id,name:alias});
      if(r?.ok){
        i.alias=r.name;
        const opt=Array.from(el("instance").options).find(o=>o.value===i.id);
        if(opt)opt.textContent=choice(i);
      }
    }
    cards();refreshWorkspace();
  }
  /* 仙宫云自带的页面：地址带令牌，只由后端打开，不经过界面。应用还在启动时也能用 */
  async function openPage(i,page){
    if(!i)return;
    const r=await App.api.cloud_request("instance_page",{iid:i.id,page}).catch(()=>null);
    if(!r?.ok)fail(r?.error||"没能打开页面，请稍后重试");
  }
  // 桥接插件：自动找到云端的 custom_nodes 装好并重启；装不进去的再给压缩包自己装
  async function bridgeInstall(i){
    const on=isOn(i)&&(!kindOf(i)||kindOf(i)==="comfy");
    const answer=await App.modal("安装桥接插件"+(on?" · "+title(i):""),`<div class="x-edit-fields"><div>别的作者的 ComfyUI 镜像，模型、输出、端口的位置都不一样。装上这个插件，启动器就能自动认出来；仙宫云的 SSH 入口断掉时，也能改从网页地址连进去。</div>
      <div class="hint">${on?"自动安装：启动器自己找到云端的 custom_nodes 放进去，再重启一次 ComfyUI。正在跑图的话不会重启。":"在启动器里打开 ComfyUI 实例时会自动装好。要给已经开着的实例装，请先在左上角选中它。"}</div></div>`,
      [...(on?[{id:"auto",label:"自动安装",kind:"primary"}]:[]),{id:"zip",label:"下载压缩包，自己装",...(on?{}:{kind:"primary"})},{id:"cancel",label:"取消"}]);
    if(answer==="zip")return call("bridge_zip");
    if(answer!=="auto")return;
    let r=await call("bridge_install",{iid:i.id});
    if(r?.choices?.length){
      const pick=await App.modal("选择正在用的 ComfyUI",`<div class="hint">这台实例里有几个 ComfyUI，分不清哪个在用。选好以后会记住。</div>`,
        [...r.choices.slice(0,6).map((path,n)=>({id:"r"+n,label:path})),{id:"cancel",label:"取消"}]);
      if(!/^r\d$/.test(pick||""))return;
      r=await call("bridge_install",{iid:i.id,root:r.choices[+pick.slice(1)]});
    }
    if(!r?.ok||r.choices||r.warning)return;
    if(r.busy===null&&r.can_restart)return App.toast("插件已装好。查不到云端有没有在跑图，确认没有任务后点「重启应用」生效","ok",8000);
    if(r.busy)return App.toast("插件已装好。云端正在跑图，跑完后点「重启应用」生效","ok",6000);
    if(r.can_restart)return call("restart_app",{iid:i.id});
    if(r.ready)return call("open",{iid:i.id});
    App.toast("插件已装好。这台认不出启动命令，请把实例停止再启动","ok",8000);
  }
  async function setSyncFolder(i,folder){
    const r=await App.api.cloud_request("sync_folder",{iid:i.id,folder}).catch(()=>null);
    if(!r?.ok){fail(r?.error||"无法保存同步文件夹");return;}
    i.sync_folder=r.sync_folder;cards();refreshWorkspace();
    App.toast(r.sync_folder?"新图会同步到 "+r.sync_folder:"已恢复默认同步文件夹","ok");
  }
  async function syncFolder(i){
    if(!i)return;
    const answer=await App.modal("同步文件夹 · "+title(i),`<div class="x-edit-fields"><div><div class="hint">现在同步到</div><div class="x-sync-path">${esc(i.sync_folder||i.sync_default||"默认文件夹")}</div></div><div class="hint">txt2img-images、img2img-images 等分类和日期文件夹原样保留。重名时新图自动改名，不覆盖已有文件。更换后只影响新图，之前同步的图留在原处，输出管理里照常显示。</div></div>`,
      [{id:"pick",label:"选择文件夹…",kind:"primary"},...(i.sync_folder?[{id:"reset",label:"恢复默认"}]:[]),{id:"cancel",label:"取消"}]);
    if(answer==="reset")return setSyncFolder(i,"");
    if(answer!=="pick")return;
    const d=await App.api.choose_directory("选择同步文件夹 · "+title(i),i.sync_folder||"");
    if(d?.path)await setSyncFolder(i,d.path);
  }
  function prep(kind,src,image){
    el("new-kind").value=kind;newKind();el("source").value=src;source();
    if(image)el("image").value=image;
    el("url").value="";custom();el("deploy-wait").checked=false;
    goPage("deploy");
  }
  function library(){
    const rows=images.map(m=>({id:m.id,name:m.unnamed?`未命名镜像 ${String(m.id).slice(0,8)}`:(m.name||m.id),kind:m.id===trainer?"trainer":m.hint,src:"private",owner:m.original_owner,size:m.size}));
    for(const [id,name] of community().slice(1))rows.push({id,name,kind:"comfy",src:"community",saved:Object.hasOwn(favorites,id)});
    if(!rows.some(m=>m.id===trainer))rows.push({name:"WWY LoRA 训练器",id:trainer,kind:"trainer",src:"community"});
    rows.push({id:"",name:"Forge Neo · 全新安装",kind:"webui",src:"public"});
    const q=el("image-query").value.trim().toLowerCase(), filter=el("image-filter").value;
    const visible=rows.filter(m=>(!filter||filter===m.src||filter===m.kind||(filter==="saved"&&m.saved))&&
      [m.name,m.id,names[m.kind]].join(" ").toLowerCase().includes(q));
    el("image-count").textContent=visible.length+" / "+rows.length;
    const box=el("image-list");box.replaceChildren();
    if(!visible.length)box.textContent="没有匹配的镜像";
    for(const m of visible){
      const row=document.createElement("div");
      row.className="x-image-row";
      const src=m.saved?"收藏":m.src==="private"?"私有镜像":m.kind==="trainer"?"指定镜像":m.src==="public"?"基础环境":"社区镜像";
      row.innerHTML=`<div class="x-image-desc"><b>${esc(m.name)}</b><div class="hint">${esc([src,names[m.kind]||(m.kind==="other_trainer"?"旧训练器":"类型待确认"),fmtSize(m.size),m.id.slice(-8)].filter(Boolean).join(" · "))}</div></div>`;
      function add(text,fn){
        const btn=document.createElement("button");btn.className="btn btn-sm";btn.textContent=text;btn.onclick=fn;row.append(btn);
      }
      if(m.saved)add("取消收藏",()=>call("favorite",{image:m.id,name:""}));
      if(m.src==="community")add("详情",()=>call("portal",{image:m.id}));
      if(m.kind==="trainer")add("部署…",()=>prep("trainer","community",trainer));
      else if(m.kind==="other_trainer")add("用指定训练器…",()=>prep("trainer","community",trainer));
      else if(m.kind==="webui"&&!m.owner&&m.src==="private")row.append("仅支持自有 WebUI");
      else{
        if(!m.kind||m.kind==="comfy")add(m.kind?"部署…":"按 ComfyUI 部署…",()=>prep("comfy",m.src,m.id));
        if((!m.kind&&m.owner)||m.kind==="webui")add(m.kind?"部署…":"按 WebUI 部署…",()=>prep("webui",m.src,m.id));
      }
      box.append(row);
    }
  }
  async function addBookmark(){
    let name,image;
    const ok=await App.modal("添加 ComfyUI 镜像",`<div class="x-edit-fields">
      <label>镜像链接或 ID<input id="x-book-id" type="text" placeholder="https://www.xiangongyun.com/image/detail/…"></label>
      <label>名称<input id="x-book-name" type="text" maxlength="90" placeholder="例如，常用的视频工作流"></label>
      <div class="hint">只添加到启动器，不开机。${remembered?"":"未勾选加密记住，收藏只在本次登录有效。"}</div></div>`,
      [{id:"ok",label:"添加",kind:"primary"},{id:"cancel",label:"取消"}],
      {onClose:()=>{name=el("book-name").value.trim();image=el("book-id").value.trim();}});
    if(ok!=="ok")return;
    if(!name||!image)return fail("请填写镜像名称和链接");
    if(presets.slice(1).some(([id])=>image.includes(id)))return fail("该镜像已在社区列表中");
    const result=await call("favorite",{name,image});
    if(result?.ok){el("image-filter").value="saved";el("image-query").value="";library();}
  }

  function versionCards(){
    const host=el("version-list");
    if(!host)return;
    const i=current(), k=kindOf(i);
    el("version-title").textContent=i?title(i)+" · "+kindName(i):"请选择实例";
    el("version-save").hidden=k!=="webui";
    host.replaceChildren();
    const choices=k==="trainer"?[{name:"WWY LoRA 训练器",id:trainer}]:
      images.filter(m=>(k==="comfy"||(k==="webui"&&m.original_owner))&&(!m.hint||m.hint===k));
    if(!choices.length)host.textContent="暂无匹配的私有镜像。";
    for(const m of choices){
      const row=document.createElement("div"),text=document.createElement("span"),button=document.createElement("button");
      row.className="x-row x-file";text.textContent=m.name+" · "+m.id.slice(-8)+(i?.image_id===m.id?" · 当前":"");
      button.className="btn btn-xs";button.textContent="用此镜像新建…";
      button.onclick=()=>{
        el("new-kind").value=k;newKind();
        if(k!=="trainer"){el("source").value="private";source();el("image").value=m.id;custom();}
        goPage("deploy");
      };
      row.append(text,button);host.append(row);
    }
  }
  function selectInstance(id,refresh=true){
    el("instance").value=id;
    choose();
    if(refresh)goPage(App.currentPage||"launch");
  }
  /* 启动参数：后端有 config_get 时跟本地一样按「高级选项」生成；老后端退回旧的勾选项 */
  function commandText(i){
    if(!i)return "（默认）";
    if(kindOf(i)==="trainer")return "训练器不需要启动参数";
    if(cfgSupported&&cfgCmd[i.id]!=null)return cfgCmd[i.id]||"（默认）";
    return [...opts().flags,el("port").value?"--port "+el("port").value:""].filter(Boolean).join(" ")||"（默认）";
  }
  function supportCfg(ok,r){
    // 单台实例读不出来（还没识别类型、是训练器）不等于后端不支持：只有后端说不认识这个操作才以后都不问
    if(ok)cfgSupported=true;
    else if(/^未知操作/.test(r?.error||""))cfgSupported=false;
    document.body.classList.toggle("x-cfg",ok);
  }
  async function loadCmd(id){
    if(!id||cfgSupported===false)return;
    let r=null;
    try{r=await App.api.cloud_request("config_get",{iid:id});}catch(e){r=null;}
    const ok=!!(r&&r.ok!==false&&r.config);
    if(id===iid())supportCfg(ok,r);
    if(ok)cfgCmd[id]=r.cmd_args??"";
    if(el("command")&&id===iid())el("command").textContent=commandText(current());
  }
  function refreshWorkspace(){
    if(!el("quick"))return;
    refreshStatus();
    const i=current(),id=i?.id||"",running=isOn(i),scope=enabled&&online,busy=busyFor(id);
    if(online&&i&&id!==savedCurrent){   // 换了实例马上存，下次打开启动器还是它
      savedCurrent=id;
      App.api.cloud_request("select_instance",{iid:id}).catch(()=>{});
    }
    const k=enabled?[id,i?.status,kindOf(i),i?.profile?.root,i?.profile?.port,i?.profile?.paths?.models,i?.profile?.paths?.output,syncEnabled].join("|"):"";
    el("side").hidden=!scope;
    el("instance").title=i?choice(i):"";
    el("quick").disabled=busy||!i||(!running&&(i.hint==="other_trainer"||["shutting_down","shutdown_backing_up"].includes(i.status)));
    el("quick").dataset.state=busy?"starting":running?"ready":"idle";
    el("quick-text").textContent=busy?"处理中":stateText(i);
    el("quick-action").textContent=busy?"":running?"停止 ■":"启动 ▶";
    el("dot").dataset.state=running?"ready":"idle";
    document.body.classList.toggle("x-online",scope);
    document.body.classList.toggle("x-trainer",scope&&kindOf(i)==="trainer");
    document.body.classList.toggle("x-library",scope&&modelSource==="cloud");
    el("quick").hidden=!scope;
    el("transfer-prefs").hidden=!online;
    el("connect-prefs").hidden=online;
    el("sync-enabled").checked=syncEnabled;
    const syncTo=i?i.sync_folder||i.sync_default||"默认文件夹":"请先选择实例";
    el("sync-path").textContent=syncTo;el("sync-path").title=syncTo;
    el("sync-folder").disabled=el("outputs-folder").disabled=!i;
    el("pages").hidden=!running;
    el("ai-enabled").checked=!!i?.ai_enabled;
    el("ai-enabled").disabled=!scope||!i||busy||!names[kindOf(i)];
    el("ai-state").textContent=label()+" · "+(!scope?"请切换到仙宫云":!i?.ai_enabled?"未授权":i.ai_connected?"已连接本机 AI":"等待一键启动");
    el("method").value=relay;
    for(const box of document.querySelectorAll("[data-x-mirror]"))box.checked=!!mirror[box.dataset.xMirror];
    el("mirror-refresh").hidden=!mirror[kindOf(i)];
    el("mirror-refresh").disabled=busy||!running;
    el("instance-title").textContent=label();
    el("instance-summary").textContent=i?kindName(i)+" · "+(i.gpu_model||""):"请先部署实例";
    el("command").textContent=commandText(i);
    el("settings-label").textContent=label();
    el("open").textContent="一键启动";
    el("open").disabled=!i||i.hint==="other_trainer"||["shutting_down","shutdown_backing_up"].includes(i.status);
    el("release").textContent="停止";
    // 重启启动器后通道会断，但实例和应用还在跑：照样能点，点了先连上再打开
    el("browser").disabled=busy||!running||i.hint==="other_trainer";
    el("status").innerHTML=statePill(i);
    el("launch-options").hidden=!i;
    el("save-opts").disabled=!i||busy;
    el("warning").textContent=i?.hint==="other_trainer"?"旧版训练器不支持，请部署指定的 WWY 训练器。":"";
    for(const n of document.querySelectorAll(".x-target"))n.textContent=label();
    for(const node of document.querySelectorAll(".x-progress-text"))node.textContent=navTask()===id?taskText(id):navTask()?(navTask()==="deploy"?"部署":shortName(navTask()))+" · "+(taskText(navTask())||"处理中"):"";
    el("nav-progress").hidden=!enabled||!tasks.size;
    el("open").disabled||=busy;el("release").disabled=busy||!i||i.status!=="running";
    const rs=el("restart");   // 初始化早期面板还没建好
    if(rs){rs.disabled=busy||!running||!names[kindOf(i)];rs.hidden=!!i&&i.hint==="other_trainer";}
    el("cancel").hidden=!busy;
    if(el("boot-gpus"))lockGpus(i);
    if(el("deploy"))el("deploy").disabled=busyFor("deploy");
    // 状态栏跟着当前选中的实例：它在忙就显示它的进度，切走了就收起别的实例的旧提示
    if(busy&&el("notice")){el("notice").hidden=false;el("notice").classList.remove("bad");el("progress").textContent=status=taskText(id)||"处理中";noticeOwner=id;}
    else if(noticeOwner&&noticeOwner!==id&&el("notice")){el("notice").hidden=true;noticeOwner="";}
    if(k!==lastKey){
      App.api.cloud_request("browser_target",enabled?{...opts(),iid:id||"unselected",running:running&&!!names[kindOf(i)]}:{}).catch(()=>{});
      cards();
      if(enabled&&id){
        loadCmd(id);
        if(App.currentPage==="settings"&&scope)App.pages.settings?.onShow?.();
      }
      App.perfTarget?.(enabled?(id||"none"):"",running?"running":stateText(i));
      resetSync();lastKey=k;
      if(scope&&running&&!kindOf(i)){
        const identify=()=>{
          if(!enabled||lastKey!==k||current()!==i)return;
          if(busyFor(i.id)){setTimeout(identify,300);return;}
          el("detect").click();
        };
        setTimeout(identify,50);
      }
    }
    el("relay-state").textContent=({auto:"自动 · 多路直传",direct:"多路直传",oss:"阿里云 OSS",hf:"Hugging Face"})[relay]||"";
  }
  function route(n){
    if(!enabled)return false;
    if(!online&&n!=="launcher"&&n!=="launch"){goPage("launch");return true;}
    if(n==="models")document.body.classList.toggle("x-library",modelSource==="cloud");
    if(n==="instances"||n==="versions")cards();
    if(n==="settings"){refreshWorkspace();if(online&&current())App.pages.settings?.onShow?.();}
    if(n==="deploy")el("new").open=true;
    if(n==="extensions"&&kindOf(current())==="trainer")return true;
    return ["instances","settings","deploy","launch","versions"].includes(n);
  }
  function initializeWorkspace(){
    const side=document.getElementById("sidebar");
    const nav=document.getElementById("nav");
    const switches=el("switch");
    nav.before(switches);
    switches.classList.add("x-modes");
    el("summary").hidden=true;
    nav.insertAdjacentHTML("beforebegin",'<div class="inst-switch" id="x-side" hidden><div class="is-row"><i class="is-dot" id="x-dot"></i></div><div id="x-balance" hidden></div></div>');
    el("side").firstElementChild.append(el("instance"));
    document.getElementById("global-status").insertAdjacentHTML("afterend",'<button type="button" id="x-quick" class="status-pill" hidden><span class="dot"></span><span id="x-quick-text"></span><span id="x-quick-action"></span></button><button type="button" id="x-queue" class="status-pill" hidden title="传输队列"><span class="dot"></span><span id="x-queue-text">传输</span></button>');
    document.body.insertAdjacentHTML("beforeend",'<div id="x-queue-panel" class="card" hidden><div class="xq-title"><b>传输队列</b><span class="xq-sub">每台实例按顺序传，不同实例同时传</span><button class="btn btn-xs" id="x-queue-clear">清除已结束</button><button class="btn btn-xs" id="x-queue-close">关闭</button></div><div id="x-queue-list"></div></div>');
    mount(page("launch"),'<div class="console-wrap x-only" id="x-console-box"><div class="console-head"><span>运行日志</span><span class="console-btns"><button class="btn btn-xs" id="x-tail">查看启动日志</button><button class="btn btn-xs" id="x-clear">清空</button></span></div><pre class="console" id="x-terminal"></pre></div>');
    el("main").insertAdjacentHTML("afterbegin",`<div class="x-refresh-controls"><button class="btn btn-sm" data-x-refresh id="x-refresh-launch">刷新实例</button><span class="hint x-refresh-time"></span></div><div class="inst-cards" id="x-cards"></div>
    <div id="x-launch-options"><div class="card"><div class="card-title"><span id="x-instance-title"></span><span class="card-title-hint" id="x-instance-summary"></span></div>
      <div id="x-cost"></div><div class="hint" id="x-warning"></div><div class="x-row" id="x-extra"></div></div>
    <div class="card"><div class="card-title">启动参数<button class="btn btn-xs" id="x-edit">高级选项</button></div>
    <div class="code-box" id="x-command"></div><div class="hint" id="x-info"></div></div>
    <div class="action-row" id="x-actions"><div id="x-status"></div><button class="btn" id="x-browser">在浏览器中打开</button><button class="btn" id="x-mirror-refresh" title="重新核对云端的网页文件、插件和模型列表，只补有变化的部分">刷新界面</button><span class="x-pages" id="x-pages"><button class="btn" id="x-page-xgcos" title="在浏览器打开仙宫云自带的桌面">仙宫云 OS</button><button class="btn" id="x-page-jupyter" title="在浏览器打开 Jupyter">Jupyter</button></span></div>
    <div class="hint" id="x-wait-place"></div>
    <div class="card"><div class="card-title">输出图片<span class="card-title-hint" id="x-sync-label"></span></div>
    <div class="action-row"><button class="btn" id="x-out">输出目录</button><button class="btn" id="x-models">模型管理</button><button class="btn" id="x-files-open">传输文件</button></div></div></div>
    <div class="action-row"><button class="btn" id="x-admin">实例管理</button><button class="btn" id="x-create">部署新的实例…</button></div>`);
    const oldCard=el("kind").closest(".card");
    el("cost").append(el("price"));
    el("cost").insertAdjacentHTML("beforeend",'<div class="hint" id="x-balance-main" hidden></div>');
    el("extra").append(el("inspect"),el("save"));
    el("info").append(el("stats"));
    el("actions").prepend(el("open"),el("release"),el("restart"));
    el("open").className="btn btn-primary btn-lg";el("release").className="btn btn-lg";
    el("wait-place").append(el("boot-gpu-label"),el("wait-label"),oldCard.querySelector(".x-usage"));
    mount(page("instances"),`<div class="x-only x-area" id="x-workspace">
      <div class="action-row" id="x-manager-actions"><button class="btn btn-primary" id="x-add">部署新的实例…</button><button class="btn" id="x-edit-instance">高级选项</button><button class="btn" id="x-bridge-zip" title="别的作者的 ComfyUI 镜像，目录和端口都不一样；装上这个插件启动器就能认出来">安装桥接插件…</button></div>
      <div class="hint" id="x-inventory-warning" hidden></div><div class="x-refresh-row"><div class="card-title">已有实例<span class="card-title-hint" id="x-counts"></span></div>
      <div id="x-refresh-controls" class="x-refresh-controls">
        <label class="chk-row"><input type="checkbox" id="x-auto-refresh" checked><i></i><span>每 30 秒自动刷新</span></label>
        <span class="hint x-refresh-time" role="status"></span></div></div>
      <div id="x-manage"></div>
      <section class="card" id="x-library-box">
        <div class="x-refresh-row"><div class="card-title">可部署镜像<span class="card-title-hint" id="x-image-count"></span></div><div class="x-refresh-controls"><span class="hint x-refresh-time"></span><button type="button" class="btn btn-sm" id="x-refresh-images" data-x-refresh>刷新镜像</button></div></div>
        <div class="action-row"><input id="x-image-query" type="search" placeholder="搜索镜像名称、作者或 ID" aria-label="搜索镜像">
          <select id="x-image-filter" aria-label="筛选镜像"><option value="">全部来源</option><option value="private">我的私有镜像</option><option value="saved">我的收藏</option><option value="community">社区镜像</option><option value="comfy">ComfyUI</option><option value="webui">WebUI</option><option value="trainer">训练器</option></select>
          <button class="btn" id="x-bookmark">添加 ComfyUI 镜像…</button></div>
        <div id="x-image-list"></div>
        <div class="hint">可添加其他作者的 ComfyUI 镜像。部署前请核对作者、镜像费用和显卡报价。</div>
      </section>
      <section class="card"><div class="card-title">本地模型库与输出<span class="card-title-hint x-target"></span></div>
        <div class="action-row"><button class="btn" id="x-from-library">从本地模型库发送 LoRA</button><button class="btn" id="x-upload-more">传输模型或训练集</button><button class="btn" id="x-sync-prefs">中转与同步设置</button></div>
        <div class="hint" id="x-manager-sync"></div>
      </section>
    </div>`);
    on("bookmark",addBookmark);
    on("bridge-zip",()=>bridgeInstall(current()));
    el("image-query").oninput=library;change("image-filter",library);
    on("from-library",()=>el("local-models").click());
    on("upload-more",()=>go("data"));
    on("sync-prefs",()=>goPage("launcher"));
    mount(el("manager-actions"),'<button class="btn" id="x-versions">版本管理…</button><button class="btn" id="x-jump-library">可部署镜像 ↓</button>');
    on("jump-library",()=>{el("library-box").scrollIntoView({block:"start"});el("image-query").focus({preventScroll:true});});
    on("versions",()=>goPage("versions"));
    el("manager-actions").append(el("console"));
    el("refresh").className="btn btn-sm";
    el("refresh-controls").prepend(el("refresh"));
    page("settings").insertAdjacentHTML("afterbegin",`<div class="x-only x-area" id="x-options"><div class="card"><div class="card-title">要设置的实例<span class="card-title-hint" id="x-settings-label"></span></div>
      <div class="row" id="x-kind-place"><button class="btn" id="x-detect">自动识别</button></div></div></div>`);
    el("kind-place").prepend(el("kind"));
    el("options").append(el("advanced"));el("advanced").open=true;el("advanced").classList.add("card");
    mount(el("options"),'<div class="action-row"><button class="btn btn-primary" id="x-save-opts">保存启动设置</button><span class="hint">启动器拉起应用时生效。作者自启动的进程沿用镜像配置。</span></div><div class="hint x-cfg-note">下面的性能参数跟本地「高级选项」是同一套，改了自动保存到这个云端实例，下次一键启动生效；应用目录、端口改完要点上面的「保存启动设置」。</div>');
    mount(page("deploy"),'<div class="x-only x-area" id="x-deployment"></div>');
    el("deployment").append(el("new"));
    mount(page("versions"),'<div class="x-only x-area card"><div class="card-title">镜像版本<span class="card-title-hint" id="x-version-title"></span></div><div class="x-refresh-controls"><button class="btn btn-sm" data-x-refresh>刷新镜像</button><span class="hint x-refresh-time"></span></div><div id="x-version-list"></div><div class="hint">从镜像创建独立实例会产生费用，当前实例保留。</div><div class="action-row"><button class="btn" id="x-version-go">实例管理</button><button class="btn" id="x-version-save" hidden>保存私有镜像</button></div></div>');
    mount(page("extensions"),'<div class="x-only x-area" id="x-node-tools"><div class="card" id="x-no-plugins">训练器不使用 WebUI 扩展或 ComfyUI 节点。</div></div>');
    el("node-tools").append(el("tools"));el("tools").querySelector("summary").textContent="桥接插件与日志";
    el("tools").querySelector("#x-repo").parentElement.hidden=true;
    page("launcher").insertAdjacentHTML("afterbegin",`<div class="card x-area" data-local-only id="x-prefs"><div class="card-title">本地与仙宫云<span class="card-title-hint" id="x-relay-state"></span></div>
      <button class="btn" id="x-connect-prefs">连接仙宫云</button><div id="x-transfer-prefs" hidden>
      <div class="form-grid"><label>文件中转方式</label><select id="x-method"><option value="auto">自动（推荐）· 已有就跳过 → 多路直传</option><option value="direct">只用多路直传（不需要账号）</option><option value="oss">阿里云 OSS · 自有私有桶</option><option value="hf">Hugging Face · 私有仓库（直传慢时用，要自己的令牌）</option></select></div>
      <div class="x-row"><button class="btn" id="x-relay-test">测一下上传速度</button><span class="hint" id="x-relay-result">需要当前实例开机；测完自动删除测试文件。</span></div>
      <div id="x-provider"></div><div class="hint">云端已有的同一文件直接跳过；启动器目录里认得的模型由云端直接下载。中转成功或失败都会清理临时文件。</div>
      <label class="chk-row"><input type="checkbox" id="x-ai-enabled"><i></i><span>当前实例的 WWY 插件使用本机 AI 接口</span></label>
      <div class="hint" id="x-ai-state"></div><div class="hint">翻译、提示词和训练器诊断跟随启动器 AI 设置。看图优先用图片反推 API。切回本地或切换实例后暂停。仅对可信实例启用，调用按你的服务商计费。</div>
      <label class="chk-row"><input type="checkbox" id="x-sync-enabled" checked><i></i><span>自动同步所有运行中实例的输出到本机</span></label>
      <div class="x-row" id="x-mirror"><span>本机界面</span>${Object.entries(names).map(([k,n])=>`<label class="chk-row"><input type="checkbox" data-x-mirror="${k}"><i></i><span>${n}</span></label>`).join("")}</div>
      <div class="hint">打开后，云端应用的网页由启动器在本机提供，线路上只传参数和结果，打开和操作会快很多。脚本、插件和批量节点仍在云端运行，参数原样发过去。网页里的大图先显示压缩预览，下载和同步的是原图。ComfyUI 的插件差异较大，默认关闭，遇到界面不对可随时关掉。</div>
      <div class="x-row"><span>同步到</span><span class="x-sync-path x-flex" id="x-sync-path"></span><button class="btn btn-sm" id="x-sync-folder">更改…</button></div><div class="hint">每个实例可以各选一个文件夹，云端的 txt2img-images、img2img-images 等分类原样保留。图片、音视频和训练器生成的 safetensors 都会同步。关闭同步不删除本机文件。</div><div class="action-row" id="x-login-actions"></div></div></div>`);
    el("login-actions").append(el("logout"));
    el("provider").append(el("oss-label").parentElement,el("hf-label").parentElement);
    oldCard.remove();
    const data=el("data");
    data.querySelector("summary").textContent="传输文件";
    page("outputs").insertAdjacentHTML("afterbegin",'<div class="x-only x-bar"><span class="hint x-flex">仙宫云实例的输出实时同步到本机，左侧「实例」按来源筛选 · 当前实例：<span id="x-sync-status"></span></span><button class="btn btn-xs" id="x-outputs-folder">同步文件夹…</button><button class="btn btn-xs" id="x-more">浏览云端文件</button></div>');
    page("models").insertAdjacentHTML("afterbegin",'<div class="x-only x-bar"><div class="chips"><button class="chip on" id="x-remote-models">当前实例</button><button class="chip" id="x-local-models">本地模型库</button></div><span class="x-target"></span><button class="btn btn-xs" id="x-pick">导入模型…</button></div>');
    page("civitai").insertAdjacentHTML("afterbegin",'<div class="x-only x-bar">下载到 <b class="x-target"></b><span class="hint">按模型类型自动放入对应目录</span></div>');
    for(const p of ["meta","wd14"]){
      page(p).insertAdjacentHTML("afterbegin",'<div class="x-only x-bar"><button class="btn btn-sm">从输出管理选图</button><span class="x-target"></span></div>');
      page(p).firstElementChild.querySelector("button").onclick=()=>goPage("outputs");
    }
    document.getElementById("main").insertAdjacentHTML("beforeend",'<div id="x-nav-progress" role="status" hidden><i class="x-nav-dot"></i><span class="x-progress-text"></span><button class="btn btn-xs" id="x-end-task">停止等待</button></div>');
    on("end-task",()=>{const key=navTask();if(!key||key===iid())return el("cancel").click();App.api.cloud_request("cancel",{iid:key}).catch(()=>{});});
    on("connect-prefs",()=>{switchMode(true);goPage("launch");});
    on("quick",()=>el(isOn(current())?"release":"open").click());
    on("clear",()=>el("terminal").textContent="");
    on("version-save",()=>el("save").click());
    on("tail",()=>el("log").click());
    on("browser",async()=>{
      const r=current()?.connected?await cloudOp("browser",{},true):null;
      if(r?.ok)return;
      if(r?.busy)return fail(r.error);
      open();
    });
    on("page-xgcos",()=>openPage(current(),"xgcos"));
    on("page-jupyter",()=>openPage(current(),"jupyter"));
    for(const id of ["sync-folder","outputs-folder"])on(id,()=>syncFolder(current()));
    on("more",()=>{el("group").value="output";go("data");el("list").click();});
    on("files-open",()=>go("data"));
    for(const [id,p] of Object.entries({edit:"settings","edit-instance":"settings",admin:"instances","version-go":"instances",create:"deploy",add:"deploy",out:"outputs",models:"models"}))on(id,()=>goPage(p));
    for(const id of ["cards","manage"])el(id).onclick=e=>{
      const b=e.target.closest("[data-xact]");if(!b)return;
      const target=b.closest("[data-target]").dataset.target;
      const act=b.dataset.xact, i=items.find(row=>row.id===target);
      if(!i)return;
      if(act==="edit")return editInstance(i);
      if(act==="trainer")return prep("trainer","community",trainer);
      if(act==="sync-folder")return syncFolder(i);
      if(["xgcos","jupyter"].includes(act))return openPage(i,act);
      if(act==="bridge-install")return bridgeInstall(i);
      if(target!==iid())selectInstance(target,false);
      if(act==="models")return el("remote-models").click();
      if(["settings","versions","outputs","civitai","extensions"].includes(act))return goPage(act);
      if(act==="inspect")goPage("launch");
      if(act==="swap-gpu"){goPage("launch");el("boot-gpu-label").scrollIntoView({block:"center"});return el("boot-gpus").querySelector("button")?.focus();}
      if(act!=="switch")el(act).click();
    };
    on("save-opts",async()=>{
      const id=iid(),r=await cloudOp("save_options"),i=items.find(x=>x.id===id);
      if(!r?.ok||!i)return;
      i.profile=r.profile;       // 等的时候可能已经换到别的实例：只改原来那台
      if(i===current()){lastKey="";choose();resetSync();}
      cards();
    });
    on("detect",async()=>{
      const id=iid(),r=await cloudOp("detect_kind"),i=items.find(x=>x.id===id);
      if(!r?.ok||!i)return;
      i.profile=r.profile;
      if(i===current())choose();
      cards();
    });
    on("pick",async()=>{
      const r=await App.api.choose_files(["模型 (*.safetensors;*.ckpt;*.pt;*.pth;*.bin;*.onnx;*.gguf;*.sft)"],true);
      if(r?.paths?.length)App.pages.models.onDropped(r.paths);
    });
    for(const [key,value] of [["remote-models","cloud"],["local-models","local"]])on(key,()=>{
      modelSource=value;el("remote-models").classList.toggle("on",value==="cloud");el("local-models").classList.toggle("on",value==="local");
      refreshWorkspace();goPage("models");
    });
    change("method",async()=>{
      const selected=el("method").value;
      if(selected==="oss"||selected==="hf"){
        el(selected+"-label").parentElement.open=true;
        el(selected==="oss"?"hf-label":"oss-label").parentElement.open=false;
      }
      const r=await App.api.cloud_request("relay_method",{method:selected}).catch(()=>null);
      if(r?.ok)relay=r.relay_method||selected;else if(r?.error)fail(r.error);
      refreshWorkspace();
    });
    on("relay-test",async()=>{
      const i=current();
      if(!isOn(i))return fail("请先启动当前实例，再测上传速度");
      el("relay-result").textContent="正在测速，约需 1 分钟…";
      const r=await cloudOp("relay_test",{},true);
      if(!r?.ok){el("relay-result").textContent=r?.error||"测速失败";return;}
      const mins=v=>v>0?Math.max(1,Math.round(1024/v/60))+" 分钟":"—";
      el("relay-result").textContent=(r.results||[]).map(x=>{const v=x.total_mbps||x.up_mbps||0;return x.label+" "+v.toFixed(2)+" MB/s（1 GB 约 "+mins(v)+"）";}).join("；")+(r.best?"。已按最快的自动走。":"");
    });
    change("ai-enabled",async()=>{
      const target=current(),allow=el("ai-enabled").checked;
      if(!target)return;
      el("ai-enabled").checked=!!target.ai_enabled;
      if(allow&&!await App.confirm("允许 "+label()+" 使用本机 AI？","只对可信实例开启。该实例中的程序可消耗你的 AI 额度，文字或图片将发送给本机配置的服务商。将自动适配支持的 WWY 插件并备份原文件，真实密钥留在本机。","允许"))return;
      if(current()?.id!==target.id||!enabled)return;
      const r=await cloudOp("ai_preference",{enabled:allow});
      if(r?.ok&&current()?.id===target.id)Object.assign(current(),{ai_enabled:r.ai_enabled,ai_connected:r.ai_connected});
      refreshWorkspace();
    });
    for(const box of document.querySelectorAll("[data-x-mirror]"))box.addEventListener("change",async()=>{
      const kind=box.dataset.xMirror;
      const r=await App.api.cloud_request("mirror_switch",{kind,enabled:box.checked}).catch(()=>null);
      if(r?.ok){mirror=r.mirror;App.toast(names[kind]+(box.checked?" 下次打开网页时使用本机界面":" 已改回云端原网页，刷新网页生效"),"ok",5000);}
      else fail(r?.error||"无法保存本机界面设置");
      refreshWorkspace();
    });
    on("mirror-refresh",()=>{if(isOn(current()))call("mirror_refresh",opts());});
    change("sync-enabled",async()=>{
      syncEnabled=el("sync-enabled").checked;refreshWorkspace();
      const r=await App.api.cloud_request("sync_preference",{enabled:syncEnabled}).catch(()=>null);
      if(!r?.ok)fail(r?.error||"本次生效，无法保存同步设置");
    });
    el("advanced").addEventListener("input",refreshWorkspace);
    refreshWorkspace();
  }


  function strips(){refreshWorkspace();}
  let noticeOwner="";   // 状态栏现在显示的是哪台实例的进度（账号级操作为空）
  function notice(text,bad=false,owner=iid()){
    noticeOwner=text?owner:"";
    status=text || "";if(text)writeLog(text);
    el("notice").hidden=!text;
    el("notice").classList.toggle("bad",bad);
    el("progress").textContent=status;
    el("cancel").hidden=!busyFor(iid());
    strips();
  }
  function setHf(on){el("hf-label").textContent="HF 私有中转 · "+(on?"已启用":"未启用");}
  function render(r,prefer,refreshing=false){
    if("sync_enabled" in r)syncEnabled=r.sync_enabled;
    if(r.mirror)mirror=r.mirror;
    if("favorites" in r){favorites=r.favorites;library();}
    if("login" in r){
      remembered=!!r.remembered;inventoryWarning=r.warning||"";favorites=r.favorites||{};
      if(!r.login){el("image-query").value="";el("image-filter").value="";}
      const previous=current(), hadItems=items.length>0, selected=el("image").value, expanded=el("new").open;
      online=r.login;
      lastRefresh=online?Date.now():0;refreshError=r.warning?"部分信息未更新":"";
      if(!online)lastAttempt=0;
      el("main").hidden=!online;
      el("login").hidden=online;
      items=r.items||[]; images=r.images||[];savedCurrent=r.current||"";
      if(!online){balance=null;showBalance();}
      else loadBalance(true);     // 登录、刷新实例、开关机之后余额和单价都可能变了
      const id=refreshing&&hadItems?prefer:prefer||r.current;
      select("instance", items.length?items.map(i=>[i.id,choice(i)]):[["","暂无实例，请先部署"]]);
      if(items.some(i=>i.id===id))el("instance").value=id;
      else if(refreshing&&hadItems&&items.length){
        el("instance").prepend(new Option("当前实例已移除，请重新选择",""));
        el("instance").value="";document.body.classList.remove("x-cfg");
        if(previous)App.toast("原实例已不在列表中，请重新选择目标","error",5000);
      }
      el("new").open=refreshing?expanded:!items.length;
      const same=refreshing&&previous&&previous.id===iid()&&previous.image_id===current()?.image_id&&kindOf(previous)===kindOf(current());
      choose(same);source();
      if(refreshing){
        const available=Array.from(el("image").options).some(o=>o.value===selected);
        if(available)el("image").value=selected;
        else if(selected){
          el("image").prepend(new Option("镜像已变更，请重新选择",""));
          el("image").value="";el("deploy-wait").checked=false;el("url").value="";
        }
        custom();
      }
      cards();
      if(online)loadQueue();
      if(online)App.api.cloud_request("sync_state",{}).then(x=>{if(x?.ok){syncStates=x.instances||{};resetSync();App.pages.outputs?.syncState?.(syncStates);}}).catch(()=>{});
    }
    if("relay_method" in r)relay=r.relay_method||"auto";
    else if("hf" in r || "oss" in r)relay=r.oss?"oss":r.hf?"hf":relay;
    if(r.log!==undefined)writeLog(r.log);
    if("hf" in r)setHf(r.hf);
    if("oss" in r)el("oss-label").textContent="阿里云 OSS 私有中转 · "+(r.oss?"已启用":"未启用");
    if(r.meta){
      const m=r.meta;
      el("stats").textContent=[m.root||"目录待指定",m.port?"端口 "+m.port:"未检测到服务",
        m.bridge?"桥接插件已连接":"",m.free?"可用 "+App.fmtBytes(m.free):"",m.gpu||"",m.paths?.models?"模型 "+m.paths.models:"",m.paths?.output?"输出 "+m.paths.output:"",m.choices?.length>1?"候选目录 "+m.choices.join(" / "):""].filter(Boolean).join("  ·  ");
    }
    if(r.plugins||r.log!==undefined){
      el("result").hidden=false;
      el("result").textContent=r.plugins?r.plugins.join("\n")||"未发现插件":r.log;
    }
    strips();
  }
  /* 某个任务的进度：记进它自己的任务表；是当前实例（或账号级操作）才显示在状态栏，别的实例写日志时带上名字 */
  function progress(key,text,bad=false){
    if(key&&tasks.has(key))tasks.get(key).status=text||"";
    if(!key||key===iid())notice(text,bad,key);
    else{if(text)writeLog("["+shortName(key)+"] "+text);cards();manager();refreshWorkspace();}
  }
  async function call(op,params={},raw=false){
    const key=taskKey(op,params);
    if(key&&tasks.has(key)){
      const error=key==="deploy"?"已有部署任务正在进行，请等它完成":"这台实例正在处理上一个操作，请等它完成";
      if(!raw)fail(error);
      return {ok:false,error,busy:true};   // raw 的调用方自己提示，别弹两条
    }
    const account=["login","logout"].includes(op);
    if(account&&tasks.size){fail("还有实例在开机、启动或传输，请等它们完成后再登录或退出");return;}
    ++refreshEpoch;
    if(key)tasks.set(key,{op,status:""});
    if(account){el("main").inert=true;el("login").inert=true;}
    const target=()=>key&&key!=="deploy"?items.find(i=>i.id===key):current();
    const slow=setTimeout(()=>{if(!result&&(key?!tasks.get(key)?.status:true))progress(key,"正在连接仙宫云…");},700);
    cards();
    const request=(action,args)=>App.api.cloud_request(action,args);
    let last, result;
    const timer=setInterval(async()=>{
      try{
        const p=await request("status",{});
        if(result||!p)return;
        // 新后端按实例给进度（tasks）；老后端只有一份 status / live_state
        // 部署拿到实例 ID 后，后端把任务改挂在实例名下
        const t=p.tasks?(key?p.tasks[key]||(key==="deploy"?Object.values(p.tasks).find(x=>x.op==="deploy"):null):null):p;
        if(!t?.status)return;
        const live=p.tasks?t.live_state:(p.current===key?p.live_state:"");
        const i=target();
        if(["open","release"].includes(op)&&i&&live&&i.status!==live){
          i.status=live;
          if(i===current()){
            el("instance").selectedOptions[0].textContent=choice(i);
            el("price").textContent=[i.image_name,i.gpu_model,i.price_per_hour!=null?"开机参考 ¥"+i.price_per_hour+"/时":"",i.id].filter(Boolean).join(" · ");
            el("wait-label").hidden=true;
          }
        }
        progress(key,String(t.status).replace(/^\[[^\]]{1,16}\]\s*/,""));   // 后端带了 [实例尾号] 前缀，前端自己加实例名
      }catch(e){}
    },900);
    try{
      const i=target();
      if(op!=="alias"&&key&&key!=="deploy"&&isOn(i)&&!kindOf(i)&&
          !["refresh","release","open","save_options","detect_kind","browser","log","bridge_install"].includes(op)){
        const identified=await request("detect_kind",{...(key===iid()?opts():params),flags:[]});
        if(!identified?.ok||!identified.profile)throw Error(identified?.error||"请先在高级选项识别应用");
        i.profile=identified.profile;
        if(i===current()){choose();params={...params,...opts()};}
        cards();
      }
      if(op==="release"&&syncEnabled&&names[kindOf(i)]&&key===iid()){
        const complete=await finishOutputs(params);
        if(complete!==true){
          if(complete||!await App.confirm("还有输出未确认同步",(shortName(key)||"当前实例")+"\n本机可能缺少最近的文件。继续关机后，可在下次开机时补传。取消则保持开机计费。","仍然关机",true))
            throw Error("已取消关机，实例仍在计费");
        }
      }
      result=await request(op,params);
      if(result?.files&&params.iid===iid()&&(params.group||el("group").value)===el("group").value)showFiles(result.files,params);
      // 刷新列表时保持用户当前选中的实例：后台的实例启动完成不抢焦点
      if(["open","deploy","release","snapshot"].includes(op)){
        const fresh=await request("refresh",{});
        if(fresh?.ok)render(fresh,op==="deploy"?fresh.current:(iid()||key),!!items.length&&op!=="deploy");
      }
      if(!result?.ok)throw Error(result?.error||"未收到云端响应");
      // 等结果的时候切到了别的实例：这台的状态、插件、日志不能画到那台上面
      if(key&&key!==iid()&&op!=="deploy"){result={...result};for(const k of ["meta","plugins","log"])delete result[k];}
      render(result,op==="refresh"?params.iid:(op==="deploy"?null:iid()||null));
      last=result.message||result.warning||"";
      const tag=key&&key!==iid()?shortName(key)+" · ":"";
      if(last&&!raw)App.toast(tag+last,result.warning?"error":"ok",6000);
      if(op==="deploy"&&result?.ok)goPage("launch");
      return result;
    }catch(e){
      last=e.message;
      if(!raw)fail((key&&key!==iid()?shortName(key)+" · ":"")+last);
      result={ok:false,error:last};return result;
    }finally{
      clearInterval(timer);clearTimeout(slow);
      if(key)tasks.delete(key);
      if(account){el("main").inert=false;el("login").inert=false;}
      // 设置页的中转操作有自己的提示，别把报错留在一键启动页的状态栏
      const shown=op==="relay_method"?"":last;
      if(!key||key===iid())notice(shown,!result?.ok,key);
      else if(shown)writeLog("["+shortName(key)+"] "+shown);
      cards();manager();refreshWorkspace();
      if(op==="release"&&key===iid())resetSync();
    }
  }
  // 显卡多选 + 自动排队：开机和部署共用一套。先点的优先，同一轮里哪种有库存就用哪种
  const GPUS=["NVIDIA GeForce RTX 4090 D","NVIDIA GeForce RTX 4090","NVIDIA GeForce RTX 4090 D 48G"];
  const gpuName=g=>String(g).replace("NVIDIA GeForce ","");
  const picks={boot:[],deploy:[GPUS[0]]};
  let bootIid="", bootOwn="";
  function renderGpus(which,list,own=""){
    const chosen=picks[which];
    el(which+"-gpus").innerHTML=list.map(g=>{
      const n=chosen.indexOf(g), on=n>=0;
      return `<button type="button" class="x-gpu-chip${on?" on":""}" data-gpu="${esc(g)}" aria-pressed="${on}">${on&&chosen.length>1?`<b>${n+1}</b>`:""}${esc(gpuName(g))}${g===own?"<i>当前</i>":""}</button>`;
    }).join("");
  }
  function wireGpus(which,redraw){
    el(which+"-gpus").addEventListener("click",e=>{
      const b=e.target.closest("[data-gpu]");if(!b||b.disabled)return;
      const list=picks[which], n=list.indexOf(b.dataset.gpu);
      if(n<0)list.push(b.dataset.gpu);
      else if(list.length>1)list.splice(n,1);
      else return App.toast("至少要选一种显卡","error",2500);
      redraw();
    });
    const box=el(which==="boot"?"wait":"deploy-wait"), time=el(which+"-minutes");
    const sync=()=>{time.disabled=box.disabled||!box.checked;};
    box.addEventListener("change",sync);sync();
  }
  const waitText=which=>{const m=+el(which+"-minutes").value;return "自动排队：每 30 秒查一次库存，"+(m?"最多等 "+(m<60?m+" 分钟":m/60+" 小时"):"一直等到有卡")+"。排到后会自动开机并开始计费，人不在也一样。排队期间别关启动器。\n";};
  function bootGpu(i,off,preserve,unsupported){
    const own=i?.gpu_model||"", list=own&&!GPUS.includes(own)?[own,...GPUS]:GPUS;
    // 换了实例、正在运行、或者平台上的显卡已经变了，就回到它自己的显卡
    if(!preserve||!off||bootIid!==(i?.id||"")||bootOwn!==own)picks.boot=[own||GPUS[0]];
    bootIid=i?.id||"";bootOwn=own;
    el("boot-gpu-label").hidden=!i||!i.retain||unsupported;
    renderGpus("boot",list,own);
    el("boot-gpu-tip").textContent=off?"可以多选，按点选顺序优先，哪种先有就用哪种。换卡后磁盘和文件都保留，单价按实际显卡算":"要换显卡，先点「停止」关机，再选";
    lockGpus(i);
  }
  // 运行中或正在排队 / 开机时不能改；任务开始和结束都会经过 refreshWorkspace 重新算一次
  function lockGpus(i){
    const locked=!["shutdown","stopped"].includes(i?.status)||busyFor(i?.id);
    for(const b of el("boot-gpus").children)b.disabled=locked;
    el("wait").disabled=locked;el("boot-minutes").disabled=locked||!el("wait").checked;
  }
  function choose(preserve=false){
    showBalance();
    const i=current(), p=i?.profile||{};
    if(!preserve){
      el("kind").value=p.kind||(names[i?.hint]?i.hint:"comfy");
      el("kind").disabled=!!p.kind||!!names[i?.hint];
      el("root").value=p.root||"";el("port").value=p.port||"";
      el("models-dir").value=p.paths?.models||"";el("output-dir").value=p.paths?.output||"";
    }
    const off=["shutdown","stopped"].includes(i?.status);
    const rate=i?.price_per_hour!=null?(i.status==="running"?"运行 ":"开机参考 ")+"¥"+i.price_per_hour+"/时":"";
    const disk=off&&i.retain&&i.retain_price!=null?"当前保留磁盘 ¥"+i.retain_price+"/时":"";
    const unsupported=i?.hint==="other_trainer";
    const note=unsupported?"旧训练器，请部署指定 WWY 镜像":"";
    el("price").textContent=i ? [i.image_name,i.gpu_model,disk,rate,note,i.id].filter(Boolean).join(" · ") : "";
    el("open").textContent=i?.status==="running"?"连接并打开浏览器":"启动并打开浏览器";
    ["open","release","inspect","save"].forEach(k=>el(k).disabled=!i||unsupported);
    el("release").disabled=!i||i.status!=="running";
    if(["shutdown_backing_up","shutting_down"].includes(i?.status)){
      el("open").textContent=states[i.status];
      el("open").disabled=true;
    }
    el("wait-label").hidden=!off||!i?.retain||unsupported;
    if(!preserve||!off)el("wait").checked=false;
    bootGpu(i,off,preserve,unsupported);
    if(!preserve||!isOn(i)){
      el("stats").textContent="";el("result").hidden=true;el("files").replaceChildren();
    }
    if(!preserve)flags();
    strips();
  }
  function flags(){
    const k=el("kind").value;
    el("save").hidden=k!=="webui";
    el("flags").replaceChildren();
    const list={comfy:["--lowvram","--normalvram","--highvram","--disable-auto-launch","--use-pytorch-cross-attention","--disable-xformers","--preview-method=auto","--disable-all-custom-nodes"],webui:["--api-log","--skip-version-check","--disable-all-extensions","--gradio-debug"],trainer:["--wait-port"]};
    const captions=["低显存","标准显存","高显存","禁止自动唤起","PyTorch 注意力","禁用 xFormers","自动预览","禁用全部自定义节点","API 日志","跳过版本检查","禁用全部扩展","Gradio 调试","等待端口释放"];
    const descriptions=Object.fromEntries(Object.values(list).flat().map((key,n)=>[key,captions[n]]));
    for(const flag of list[k]){
      const row=document.createElement("label"), box=document.createElement("input");
      box.type="checkbox";box.value=flag;box.checked=current()?.profile?.flags?.includes(flag)||false;
      row.className="chk-row";row.title=flag;
      const caption=document.createElement("span");caption.textContent=descriptions[flag];
      row.append(box,document.createElement("i"),caption);
      box.oninput=()=>{if(box.checked&&flag.endsWith("vram"))el("flags").querySelectorAll("input").forEach(b=>{if(b!==box&&b.value.endsWith("vram"))b.checked=false;});};el("flags").append(row);
    }
    ["bridge","plugin","plugins","repo"].forEach(id=>el(id).hidden=k==="trainer");
  }
  function newKind(){
    const k=el("new-kind").value;
    select("source",k==="comfy"?[["community","社区镜像"],["private","我的私有镜像"]]:
      k==="trainer"?[["community","指定的 WWY 训练器"]]:[["public","全新安装 Forge Neo"],["private","我的原创私有镜像"]]);
    source();
  }
  function source(){
    const k=el("new-kind").value, priv=el("source").value==="private";
    const rows=images.filter(i=>(!i.hint||i.hint===k)&&(k==="comfy"||i.original_owner)).map(i=>[i.id,i.name+" · "+i.id.slice(-8)]);
    select("image",priv?(rows.length?rows:[["","暂无符合要求的私有镜像"]]):k==="trainer"?[[trainer,"WWY LoRA 训练器"]]:k==="webui"?[["","仙宫云 Miniconda 3.12 · CUDA 12.8"]]:community());
    el("about").textContent=priv?"请选包含目标应用的私有镜像。":
      k==="trainer"?"已绑定你的 WWY 训练器，镜像开机自启。":
      k==="webui"?"首次在 /root/wwy-forge 安装 Forge Neo 和桥接扩展。安装期间计费，底模需另行下载。":
      "兼容多作者镜像。自动识别运行中的 ComfyUI，未自启时尝试从应用目录启动。特殊环境请填目录和端口。";
    custom();
  }
  function custom(){
    const show=el("new-kind").value==="comfy"&&el("source").value==="community"&&!el("image").value;
    el("url").hidden=el("ulabel").hidden=!show;
  }
  const newImage=()=>el("url").hidden?el("image").value:el("url").value.trim();
  async function deploy(){
    const kind=el("new-kind").value, gpus=[...picks.deploy], image=newImage(), source=el("source").value;
    if(!image&&source!=="public")return fail("请选择镜像或填入镜像链接");
    const detail=names[kind]+" · "+gpus.map(gpuName).join(" 或 ")+" × 1\n"+(image||"仙宫云基础环境 + Forge Neo");
    const wait_gpu=el("deploy-wait").checked;
    if(await App.confirm("创建按量计费实例",detail+"\n请先核对平台报价。"+(wait_gpu?waitText("deploy"):"")+"GPU、镜像和磁盘可能收费，部署或安装失败仍可能计费。关闭启动器不会关机。只使用你信任的镜像。","确认部署",true)){
      const wait_minutes=+el("deploy-minutes").value;
      el("deploy-wait").checked=false;el("deploy-minutes").disabled=true;
      await call("deploy",{kind,gpu:gpus[0],gpus,image,source,wait_gpu,wait_minutes});
    }
  }
  async function open(){
    if(!current())return;
    if(busyFor(iid()))return fail("这台实例正在处理上一个操作");
    const boot=["stopped","shutdown"].includes(current()?.status);
    const wait_gpu=boot&&el("wait").checked;
    const own=current().gpu_model||"", swap=boot&&!el("boot-gpu-label").hidden&&(picks.boot.length>1||picks.boot[0]!==own);
    const gpus=swap?[...picks.boot]:[], wait_minutes=+el("boot-minutes").value;
    if(boot&&!await App.confirm("开机并计费",label()+" · "+(swap?"显卡 "+gpus.map(gpuName).join(" 或 ")+"（原来是 "+(gpuName(own)||"未知")+"）。单价按实际开到的显卡算，以仙宫云报价为准。":(own||"GPU")+" · 开机参考 ¥"+(current().price_per_hour??"待核对")+"/时。")+"\n"+(wait_gpu?waitText("boot"):"")+"实际以平台账单为准，用完请关机释放 GPU。",wait_gpu?"开始排队":"确定开机"))return;
    return call("open",{...opts(),boot,wait_gpu,wait_minutes,...(swap?{gpus}:{}),auto_kind:!kindOf(current())});
  }
  function go(id){
    mode(true);App.showPage("launch");
    if(id&&online){el(id).open=true;el(id).scrollIntoView({block:"nearest"});}
  }
  async function transfer(op,args){
    // 在本地模式下（比如模型管理页的「发送 LoRA 到仙宫云」）也能直接发：先恢复登录，再在确认框里写明发到哪台实例
    if(!lab)return fail("请先在「启动器设置 → 实验室」打开仙宫云");
    if(!enabled)await restore();
    if(!current()){go("data");return fail("请先登录并选择目标实例，再重新发起传输");}
    const destination=opts();
    if(!isOn(current()))return fail("当前实例未运行，请先点击一键启动");
    if(!await App.confirm("传输到 "+label(),op==="upload"?"发送以下文件到当前镜像："+args.paths.map(p=>p.split(/[\\/]/).pop()).join("、"):
      "将 "+args.items.length+" 个文件按类型放到云端。网站模型会经本机临时缓存。","开始传输"))return;
    if(!lab||destination.iid!==iid())return fail("实例已切换，请重新选择文件");
    return enqueue(op,{...destination,...args});
  }
  /* ---------- 传输队列：模型、插件、脚本都排队传，每台实例按顺序一个个传，不同实例同时传 ---------- */
  let queue=new Map(), paused=[];
  const QKIND={upload:"模型",catalog:"目录",website:"网站",plugin:"插件",script:"脚本"};
  const QSTATE={queued:"排队中",running:"传输中",done:"完成",failed:"失败",canceled:"已取消"};
  const pending=id=>[...queue.values()].filter(q=>q.iid===id&&["queued","running"].includes(q.status));
  async function enqueue(kind,params){
    let r;
    try{r=await App.api.cloud_request("queue_add",{...params,kind});}catch(e){r={ok:false,error:e.message};}
    if(!r?.ok)return fail(r?.error||"加入传输队列失败");
    App.toast("已加入传输队列 · "+(r.ids?.length||1)+" 项，可在顶栏「传输」查看进度","ok",4000);
    await loadQueue();
    return r;
  }
  async function loadQueue(){
    try{const r=await App.api.cloud_request("queue_list",{});if(r?.ok){queue=new Map((r.items||[]).map(q=>[q.id,q]));paused=r.paused||[];queueWarn=r.warning||"";renderQueue();}}catch(e){}
  }
  function queueEvent(e){
    const list=e?.items;
    if(e?.paused){paused=e.paused;queueWarn=e.warning||"";}
    for(const q of list||[]){
      const before=queue.get(q.id)?.status;queue.set(q.id,q);
      if(before&&before!==q.status&&["done","failed"].includes(q.status)){
        App.toast((q.status==="done"?"传输完成 · ":"传输失败 · ")+q.name+(q.status==="done"?(q.warning?"（"+q.warning+"）":""):"："+(q.error||"")),q.status==="done"&&!q.warning?"ok":"error",q.status==="done"?4000:8000);
        if(q.status==="done"&&q.iid===iid()){
          if(["upload","catalog","website"].includes(q.kind)&&App.currentPage==="models")App.pages.models?.cloudChanged?.();
          if(["plugin","script"].includes(q.kind)&&App.currentPage==="extensions")App.pages.extensions?.onShow?.();
        }
      }
    }
    renderQueue();
  }
  let queueWarn="";
  const fmtEta=s=>!(s>0)?"":s<60?Math.ceil(s)+" 秒":s<3600?Math.round(s/60)+" 分钟":(s/3600).toFixed(1)+" 小时";
  function renderQueue(){
    const list=[...queue.values()], live=list.filter(q=>["queued","running"].includes(q.status));
    const pill=el("queue"), run=list.filter(q=>q.status==="running");
    pill.hidden=!list.length;
    const pct=run.length?Math.round(run.reduce((n,q)=>n+(q.progress||0),0)/run.length*100):0;
    el("queue-text").textContent=live.length?"传输 "+live.length+(run.length?" · "+pct+"%":""):"传输 · 完成";
    pill.dataset.state=paused.some(id=>pending(id).length)&&!run.length?"error":live.length?"starting":list.some(q=>q.status==="failed")?"error":"idle";
    const box=el("queue-list");
    if(el("queue-panel").hidden)return;
    if(!list.length){box.innerHTML='<div class="xq-empty">队列是空的。上传模型、插件或脚本时会排进这里。</div>';return;}
    const groups=new Map();
    for(const q of list){   // 后端给的就是实际传输顺序，「置顶 / 上移」改的也是它
      if(!groups.has(q.iid))groups.set(q.iid,[]);groups.get(q.iid).push(q);}
    const order={running:0,queued:1,failed:2,canceled:3,done:4};
    box.innerHTML=(queueWarn?`<div class="xq-warn">${esc(queueWarn)}</div>`:"")+[...groups].map(([id,rows])=>`<div class="xq-group"><div class="xq-head"><span>${esc(shortName(id))}</span><em>${pending(id).length?pending(id).length+" 项未完成":""}</em>${paused.includes(id)&&rows.some(q=>q.status==="queued")?`<button class="btn btn-xs" data-qact="resume" data-qid="${esc(id)}" title="断线或重启后队列会暂停，确认实例在运行后点继续">继续传输</button>`:""}</div>`+
      (paused.includes(id)&&rows.some(q=>q.status==="queued")?'<div class="xq-paused">已暂停：实例断线或启动器重启过，开机后点「继续传输」</div>':"")+
      rows.sort((a,b)=>order[a.status]-order[b.status]).map(q=>{
        const p=Math.round((q.progress||0)*100), size=q.size?App.fmtBytes(q.done_bytes||0)+" / "+App.fmtBytes(q.size):"";
        const meta=q.status==="failed"||q.status==="canceled"?(q.error||QSTATE[q.status]):q.status==="running"?[q.message,size,q.speed?App.fmtBytes(q.speed)+"/s":"",q.eta?"剩 "+fmtEta(q.eta):""].filter(Boolean).join(" · "):q.status==="done"?(q.warning||q.message||"完成"):size||"等待前面的传完";
        const act=(a,t)=>`<button class="btn btn-xs" data-qact="${a}" data-qid="${esc(q.id)}">${t}</button>`;
        const acts=q.status==="queued"?act("top","置顶")+act("up","上移")+act("cancel","取消"):q.status==="running"?act("cancel","停止"):["failed","canceled"].includes(q.status)?act("retry","重试"):"";
        return `<div class="xq-item" data-state="${q.status}"><div class="xq-top"><span class="xq-kind">${q.kind==="upload"&&q.role==="input"?"图片":QKIND[q.kind]||q.kind}</span><b title="${esc(q.name)}">${esc(q.name)}</b><span class="xq-num">${q.status==="running"?p+"%":QSTATE[q.status]||""}</span></div>
          <div class="xq-bar"><i style="width:${q.status==="done"?100:p}%"></i></div><div class="xq-meta" title="${esc(meta)}">${esc(meta)}</div>${acts?'<div class="xq-acts">'+acts+"</div>":""}</div>`;
      }).join("")+"</div>").join("");
  }
  async function queueAction(act,id){
    const op={cancel:"queue_cancel",retry:"queue_retry",top:"queue_move",up:"queue_move",resume:"queue_resume"}[act];
    const r=await App.api.cloud_request(op,act==="resume"?{iid:id}:act==="top"||act==="up"?{id,to:act}:{id}).catch(e=>({ok:false,error:e.message}));
    if(!r?.ok)App.toast(r?.error||"操作失败","error");
    loadQueue();
  }
  /* 从本地上传插件（整个文件夹）或单文件脚本（.py），两个分开 */
  async function uploadPlugin(){
    if(!enabled||!current())return fail("请先在仙宫云模式选择目标实例");
    if(kindOf(current())==="trainer")return fail("训练器不支持插件");
    const d=await App.api.choose_directory("选择本地插件文件夹","");
    if(!d?.path)return;
    const to=opts();
    const name=d.path.split(/[\\/]/).pop();
    if(!await App.confirm("上传插件到 "+label(),name+"\n整个文件夹放进云端"+(kindOf(current())==="comfy"?" custom_nodes":" extensions")+"（不传 .git、缓存和虚拟环境），有 requirements.txt 会自动装依赖。同名插件会先备份。重启应用后生效。","加入队列"))return;
    return enqueue("plugin",{...to,path:d.path});
  }
  async function uploadScript(){
    if(!enabled||!current())return fail("请先在仙宫云模式选择目标实例");
    if(kindOf(current())==="trainer")return fail("训练器不支持脚本");
    const r=await App.api.choose_files(["Python 脚本 (*.py)"],true);
    if(!r?.paths?.length)return;
    const to=opts();      // 确认框里写的是哪台，整批就都传到哪台，传的时候切走也不变
    if(!await App.confirm("上传脚本到 "+label(),r.paths.map(p=>p.split(/[\\/]/).pop()).join("、")+"\n放进云端"+(kindOf(current())==="comfy"?" custom_nodes（单文件节点）":" scripts 目录")+"。同名文件会先备份。重启应用后生效。","加入队列"))return;
    let last;
    for(const path of r.paths)last=await enqueue("script",{...to,path});
    return last;
  }
  async function pull(rel,target,group=el("group").value,from=iid()){
    if(from!==iid())return fail("列表是另一台实例的，请重新查看文件");
    const original=iid();
    const d=await App.api.choose_directory("保存到本机","");
    if(!d?.path||original!==iid()||!enabled)return;
    const r=await call("pull",{...opts(),group,rel,local:d.path});
    if(r?.path){
      if(target){App.showPage(target);App.pages[target].onDropped([r.path]);}
      else App.api.reveal_in_explorer(r.path);
    }
  }
  // from：这份列表是哪台实例、哪一类的，取回时要对得上
  function showFiles(files,from){
    const list=el("files");list.replaceChildren();
    if(!files.length)list.textContent="未找到文件，请核对应用目录。";
    for(const [,rel,size] of files){
      const row=document.createElement("div"), name=document.createElement("span");
      row.className="x-row x-file";name.textContent=rel+"  ·  "+App.fmtBytes(size);row.append(name);
      const actions=[["取回",""]];
      if(/\.(png|jpe?g|webp|bmp)$/i.test(rel))actions.push(["反推","wd14"],["图片信息","meta"]);
      for(const [text,target] of actions){
        const b=document.createElement("button");b.className="btn btn-xs";b.textContent=text;b.onclick=()=>pull(rel,target,from.group||undefined,from.iid);row.append(b);
      }
      list.append(row);
    }
  }
  /* 本地 ⇄ 仙宫云过场：黄色面板带警示条从左推进盖住主区 → 背后切换模式 → 再从右边推出去。
     只在用户点切换时播放；系统开了「减少动态效果」就只做一个短淡入淡出 */
  let switching=false;
  function switchMode(on){
    if(switching)return;
    const host=document.getElementById("main");
    if(enabled===on||!host||!document.body.animate){mode(on);return;}
    switching=true;
    const r=host.getBoundingClientRect();
    const reduce=matchMedia("(prefers-reduced-motion: reduce)").matches;
    const box=document.createElement("div");
    box.className="x-trans";box.setAttribute("aria-hidden","true");
    box.style.cssText=`left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px`;
    const [name,sub,code]=on?["仙宫云","CLOUD · XIANGONGYUN","MODE 02 // REMOTE"]:["本地","LOCAL · THIS PC","MODE 01 // LOCAL"];
    box.innerHTML=`<div class="xt-panel"><i class="xt-edge xt-l"></i><i class="xt-edge xt-r"></i>
      <div class="xt-body"><span class="xt-code">${code}</span><b class="xt-title">${name}</b><span class="xt-sub">${sub}</span>
      <span class="xt-bar"><i></i></span><span class="xt-hint">${on?"正在连接云端实例":"切回本机实例"}</span></div></div>`;
    document.body.append(box);
    const panel=box.firstElementChild, body=panel.lastElementChild;
    let switched=false;
    const swap=()=>{if(!switched){switched=true;mode(on);}};
    const done=()=>{clearTimeout(guard);swap();box.remove();switching=false;};
    // 保险：动画被挂起（窗口最小化、后台节流）时也要在 1.6 秒内完成切换，不能卡住
    const guard=setTimeout(done,1600);
    if(reduce){
      panel.animate([{opacity:0},{opacity:1}],{duration:120,fill:"forwards"}).finished.then(()=>{
        swap();
        return panel.animate([{opacity:1},{opacity:0}],{duration:160,delay:80,fill:"forwards"}).finished;
      }).then(done,done);
      return;
    }
    const ease="cubic-bezier(.76,0,.24,1)";
    body.animate([{opacity:0,transform:"translateX(-28px)"},{opacity:1,transform:"none"}],{duration:260,delay:150,easing:"cubic-bezier(.2,.8,.2,1)",fill:"backwards"});
    body.querySelector(".xt-bar i").animate([{transform:"scaleX(0)"},{transform:"scaleX(1)"}],{duration:520,delay:120,easing:"cubic-bezier(.3,0,.2,1)",fill:"both"});
    panel.animate([{transform:"translateX(-102%)"},{transform:"none"}],{duration:300,easing:ease,fill:"forwards"}).finished.then(()=>{
      swap();   // 面板盖住时才换内容，看不到页面重排
      return panel.animate([{transform:"none"},{transform:"translateX(102%)"}],{duration:320,delay:280,easing:ease,fill:"forwards"}).finished;
    }).then(done,done);
  }
  /* 恢复上次记住的登录：成功一次就不再做。切进仙宫云模式时做；在本地模式下点「发送到仙宫云」也先做这一步，不用先切过去 */
  let restoring=null, restoreEpoch=0;
  function restore(){
    if(!tried){tried=true;restoring=relogin();}
    return restoring||Promise.resolve();
  }
  // 仙宫云接口偶尔会断一下：多试两次；还不行就下次切进来再试，不用重启启动器
  async function relogin(){
    const epoch=restoreEpoch;
    for(let n=1;n<=3;n++){
      const r=await call("login",{restore:true},n<3);
      if(epoch!==restoreEpoch||r?.ok)return;      // 没存过登录信息也算办完了
      if(n<3)await new Promise(done=>setTimeout(done,3000*n));
      if(epoch!==restoreEpoch||online)return;     // 等的时候用户自己登录了，或者关掉了仙宫云
    }
    tried=false;
  }
  function mode(on){
    on=on&&lab;   // 过场动画播到一半时在实验室关掉了：别再切进去
    const changed=enabled!==on;
    if(changed)++refreshEpoch;
    enabled=on;
    document.body.classList.toggle("x-mode",on);
    el("panel").hidden=!on;
    el("local").classList.toggle("on",!on);el("cloud").classList.toggle("on",on);
    strips();
    if(on&&!tried)restore().then(()=>{if(enabled&&online&&App.currentPage!=="launch")goPage(App.currentPage);});
    if(changed&&App.currentPage)goPage(on&&!online?"launch":App.currentPage==="instances"&&!on&&!App.instances?.multi?"launch":App.currentPage);
  }
  const bridge={enabled:()=>enabled,route,
    configTarget:()=>enabled&&online&&current()?{iid:iid(),kind:kindOf(current()),label:label()}:null,
    configSupported:(ok,id,r)=>{supportCfg(ok,r);if(ok){cfgCmd[id]=r.cmd_args??"";}},
    configSaved:(id,r)=>{
      if(!r||r.ok===false)return;
      if(r.cmd_args!=null)cfgCmd[id]=r.cmd_args;
      if(id===iid())el("command").textContent=commandText(current());
      const i=items.find(row=>row.id===id);
      if(r.restart_needed&&isOn(i)&&cfgRestart!==id){cfgRestart=id;App.toast("已保存。云端应用正在运行，点「重启应用」后生效（不用关机）","info",6000);}
    },resync:resetSync,syncEvent,hostState:(id,state)=>{if(id===iid()&&current()){current().status=state;choose();}},
    current,kind:()=>el("kind").value,iid,label,online:()=>isOn(current()),busy:()=>busyFor(iid()),modelView:()=>enabled&&modelSource==="cloud",
    run:cloudOp,pull,transfer,uploadPlugin,uploadScript,queue:()=>[...queue.values()],upload:(paths,role)=>transfer("upload",{paths,role}),
    send:async(target,src)=>call("send",{...opts(),target,src},true)};
  /* 实验室功能（启动器设置 → 实验室 → 仙宫云）：没打开时界面里什么都不放，打开后才搭出来；
     再关掉时切回本地、停掉队列显示，登录信息留着，下次打开自动恢复 */
  let lab=false, built=false;
  function setLab(on){
    if(on===lab&&(built||!on))return;
    lab=on;
    document.body.classList.toggle("x-lab",on);
    if(on){
      if(!built){built=true;App.cloud=bridge;build();}
      // 停在某一页上打开的：让这一页按现在的状态重新显示
      if(App.currentPage==="launcher")goPage("launcher");
      return;
    }
    if(enabled)mode(false);
    tried=false;restoring=null;++restoreEpoch;++refreshEpoch;
    queue.clear();el("queue-panel").hidden=true;renderQueue();
    render({login:false,items:[],images:[]});
  }
  const labState=rows=>{const f=(rows||[]).find(x=>x.key==="xgc_cloud");setLab(!!f&&f.on&&f.ready!==false);};
  // labs:update 事件由设置页（settings.js 的 initLabs）接收后转过来：同一个事件只能挂一个处理函数
  App.pages.cloud={labState:rows=>{if(!App.remote)labState(rows);},async init(){
    if(App.remote)return;
    const r=await App.api.labs_list().catch(()=>null);
    labState(r?.features);
  }};
  function build(){
    el("switch").hidden=false;
    const minutes=w=>`<select id="x-${w}-minutes" aria-label="最多等多久" disabled><option value="30">最多等 30 分钟</option><option value="60" selected>最多等 1 小时</option><option value="180">最多等 3 小时</option><option value="480">最多等 8 小时</option><option value="0">一直等到有卡</option></select>`;
    el("panel").innerHTML=`<div class="x-sticky x-row" id="x-notice" hidden><span class="x-flex" id="x-progress" role="status"></span><button class="btn btn-xs" id="x-cancel">停止等待</button></div>
<div class="card" id="x-login">
  <div class="x-eyebrow">XIANGONGYUN / ACCESS</div><div class="x-title">连接仙宫云</div>
  <div class="x-row"><input id="x-key" class="x-flex" type="password" autocomplete="off" placeholder="粘贴仙宫云访问令牌"><button id="x-auth" class="btn btn-accent">登录</button>
    <button class="btn" id="x-get">在本机 Edge 获取令牌</button></div>
  <label><input type="checkbox" id="x-remember"> 在此 Windows 账号下加密记住令牌和实例设置</label>
  <div class="hint">在仙宫云个人中心复制访问令牌。登录只读取实例与镜像列表，不会自动开机。</div>
</div>
<div id="x-main" hidden>
  <div class="card">
    <div class="x-eyebrow">XIANGONGYUN / COMPUTE</div>
    <div class="x-row"><span class="x-title">云端实例</span><button class="btn btn-xs x-end" id="x-refresh" data-x-refresh title="刷新实例和镜像 (F5)">刷新实例</button><button class="btn btn-xs" id="x-console">控制台</button><button class="btn btn-xs" id="x-logout">退出并清除凭据</button></div>
    <div class="x-row"><select id="x-instance" class="x-flex" aria-label="实例"></select><select id="x-kind" aria-label="应用"><option value="comfy">ComfyUI</option><option value="webui">WebUI · Forge Neo</option><option value="trainer">WWY LoRA 训练器</option></select></div>
    <div class="hint" id="x-price"></div>
    <div class="x-row"><button class="btn btn-accent btn-lg" id="x-open">启动并打开浏览器</button><button class="btn" id="x-restart" title="只重启云端的 WebUI / ComfyUI / 训练器，不关机、不重新开机计费">重启应用</button><button class="btn" id="x-inspect">检测环境</button><button class="btn" id="x-release">关机释放 GPU</button><button class="btn" id="x-save">保存私有镜像</button></div>
    <div id="x-boot-gpu-label" class="x-gpu-row" hidden><span>开机显卡</span><div class="x-gpu-chips" id="x-boot-gpus" role="group" aria-label="开机显卡，可多选"></div><span class="hint" id="x-boot-gpu-tip"></span></div>
    <div id="x-wait-label" class="x-gpu-row" hidden><label class="chk-row"><input id="x-wait" type="checkbox"><i></i><span>没有库存时自动排队等卡</span></label>${minutes("boot")}</div>
    <div class="x-usage">切回本地、退出登录或关闭启动器都不会关机。释放 GPU 后磁盘仍可能收费。SSH 通道随启动器关闭。</div>
    <div id="x-stats" class="x-stat"></div>
    <details id="x-advanced"><summary>应用目录、端口与启动参数</summary>
      <div class="x-row"><input type="text" class="x-flex" id="x-root" placeholder="自动探测应用根目录，如 /root/ComfyUI"><input type="text" id="x-port" size="14" placeholder="自动识别端口"></div>
      <div class="x-row"><input type="text" id="x-models-dir" class="x-flex" placeholder="可选 · 模型根目录，如 /data/models"><input type="text" id="x-output-dir" class="x-flex" placeholder="可选 · 输出目录，如 /data/output"></div>
      <div class="hint">同一镜像里有多个应用时可指定目录和端口。启动参数只用于 WWY 拉起的进程，不改变镜像已有的自启动项。</div>
      <div class="x-row" id="x-flags"></div>
    </details>
  </div>
  <details class="card" id="x-new"><summary>部署新实例</summary><div class="x-refresh-controls"><button class="btn btn-sm" data-x-refresh id="x-refresh-deploy">刷新镜像</button><span class="hint x-refresh-time"></span></div>
    <div class="x-fields">
      <span>应用</span><select id="x-new-kind"><option value="comfy">ComfyUI · 多作者镜像</option><option value="webui">WebUI · Forge Neo</option><option value="trainer">WWY LoRA 训练器</option></select>
      <span id="x-slabel">来源</span><select id="x-source"></select>
      <span id="x-ilabel">镜像</span><select id="x-image"></select>
      <span id="x-ulabel">链接或 ID</span><input type="text" id="x-url" placeholder="粘贴其他作者的仙宫云镜像详情链接或 ID">
      <span>显卡 × 1</span><div class="x-gpu-chips" id="x-deploy-gpus" role="group" aria-label="部署显卡，可多选"></div>
    </div>
    <div id="x-about" class="hint"></div>
    <div class="x-gpu-row"><label class="chk-row"><input id="x-deploy-wait" type="checkbox"><i></i><span>没有库存时自动排队等卡</span></label>${minutes("deploy")}<span class="hint">显卡可以多选，按点选顺序优先</span></div>
    <div class="x-row"><button id="x-deploy" class="btn btn-accent">部署并启动</button><button id="x-detail" class="btn">查看镜像与费用</button></div>
  </details>
  <details class="card" id="x-data"><summary>模型与文件 · 双向传输</summary>
    <div class="x-row"><select id="x-role"><option value="LoRA">LoRA</option><option value="Checkpoint">大模型</option><option value="DiffusionModel">DiT</option><option value="TextEncoder">文本编码器</option><option>VAE</option><option>ControlNet</option><option value="input">输入图片 / 训练集</option></select><button class="btn btn-accent" id="x-upload">从本机发送…</button><button class="btn" id="x-download">模型下载</button></div>
    <div class="hint">发送到当前实例。只向可信镜像发送文件；训练集放在 datasets/WWY。不会覆盖同名文件。</div>
    <div class="x-row"><select id="x-group"><option value="output">云端输出</option><option value="models">云端模型</option><option value="input">输入 / 训练集</option></select><button class="btn" id="x-list">查看最近 400 个文件</button></div>
    <div class="x-files" id="x-files"></div>
    <div class="hint">默认使用云端匹配下载或分片直传，无需第三方账号。中断后重发同一文件可续传。可选的两种中转互斥。</div>
    <details><summary id="x-oss-label">阿里云 OSS 私有中转 · 未启用</summary>
      <div class="hint">自有国内私有桶，仅中转 ≥ 10 MiB 的 LoRA，可能产生存储与公网流量费。请使用仅授权 wwy-transfer/ 前缀的 RAM 子账号，设置临时对象和碎片过期规则。云端只收到 30 分钟的临时下载链接。</div>
      <div class="x-row"><input id="x-bucket" type="text" class="x-flex" placeholder="私有桶名称"><input id="x-region" type="text" class="x-flex" placeholder="地域，如 cn-hangzhou"></div>
      <div class="x-row"><input id="x-ak" type="password" autocomplete="off" class="x-flex" placeholder="AccessKey ID"><input type="password" id="x-sk" autocomplete="off" class="x-flex" placeholder="AccessKey Secret"></div>
      <div class="x-row"><button class="btn" id="x-oss-on">启用国内中转</button><button class="btn" id="x-oss-off">停用</button></div>
    </details>
    <details><summary id="x-hf-label">HF 私有中转 · 未启用</summary>
      <div class="hint">启用后，≥ 10 MiB 的 safetensors LoRA 自动经 Hugging Face 私有临时仓库中转，完成后尝试删除仓库。失败时转为 SSH 直传。需有创建、写入和删除私有仓库权限，仅上传你有权传输的文件。</div>
      <div class="x-row"><input id="x-hf" class="x-flex" type="password" autocomplete="off" placeholder="HF 访问令牌"><button id="x-enable" class="btn">启用中转</button><button id="x-disable" class="btn">停用</button></div>
    </details>
  </details>
  <details class="card" id="x-tools"><summary>插件与日志</summary>
    <div class="hint">桥接插件用于从图片信息和输出管理发送工作流或参数，也会把云端 ComfyUI 的真实目录告诉启动器。同步后需重启云端应用，已有任务请先保存。</div>
    <div class="x-row"><button id="x-bridge" class="btn">同步 WWY 桥接插件</button><button id="x-plugins" class="btn">查看插件</button><button class="btn" id="x-log">查看启动日志</button></div>
    <div class="x-row"><input class="x-flex" id="x-repo" type="text" placeholder="https://github.com/作者/仓库"><button class="btn" id="x-plugin">安装云端插件</button></div>
    <pre id="x-result" hidden></pre>
  </details>
</div>
`;
    initializeWorkspace();
    newKind();
    on("local",()=>switchMode(false));on("cloud",()=>switchMode(true));
    on("get",()=>call("portal",{page:"token"}));
    on("console",()=>call("portal",{page:"console"}));
    on("detail",()=>call("portal",newImage()?{image:newImage()}:{page:"deploy"}));
    on("auth",()=>{const token=el("key").value.trim();el("key").value="";call("login",{token,remember:el("remember").checked});});
    on("logout",async()=>{if((await call("logout"))?.ok)goPage("launch");});
    wireRefresh();
    on("queue",()=>{const p=el("queue-panel");p.hidden=!p.hidden;if(!p.hidden){renderQueue();loadQueue();}});
    on("queue-close",()=>{el("queue-panel").hidden=true;});
    on("queue-clear",async()=>{await App.api.cloud_request("queue_clear",{}).catch(()=>null);loadQueue();});
    el("queue-list").addEventListener("click",e=>{const b=e.target.closest("[data-qact]");if(b)queueAction(b.dataset.qact,b.dataset.qid);});
    App.on("cloud_queue","update",queueEvent);
    on("open",open);on("deploy",deploy);
    wireGpus("boot",()=>choose(true));
    const drawDeploy=()=>renderGpus("deploy",GPUS);
    wireGpus("deploy",drawDeploy);drawDeploy();
    on("cancel",()=>{
      const job=finishing.get(iid());
      if(job){job.abort=true;App.api.cloud_request("sync_stop",{iid:iid()});return;}
      App.api.cloud_request("cancel",{iid:iid()});
    });
    on("release",async()=>{
      const target=opts();
      const left=pending(target.iid).length;
      if(!await App.confirm("关机并释放 GPU",label()+" 将中断所有运行任务。"+(left?"传输队列里还有 "+left+" 项没传完，会被取消。":"")+"保留磁盘仍可能收费。","关机",true))return;
      if(!enabled||target.iid!==iid())return fail("当前实例已改变，未关机");
      call("release",{...target,wait_shutdown:true});
    });
    on("restart",async()=>{
      const i=current(),target=opts(),app=names[kindOf(i)]||"应用";
      if(!i||!isOn(i))return fail("实例未运行");
      if(!await App.confirm("重启 "+app,label()+"\n只重启云端的 "+app+"，不关机、不重新计费开机。正在生成或训练的任务会中断，新参数、新装的插件和脚本重启后生效。","重启"))return;
      if(!enabled||target.iid!==iid())return fail("当前实例已改变，未重启");
      call("restart_app",target);
    });
    on("save",async()=>{if(await App.confirm("保存为私有镜像","可能包含当前磁盘中的私有文件并产生存储费用。保存前请清除凭据。","保存"))call("snapshot",opts());});
    change("kind",()=>{flags();refreshWorkspace();});change("instance",()=>selectInstance(iid()));change("new-kind",newKind);change("source",source);change("image",custom);
    change("group",()=>el("files").replaceChildren());
    for(const id of ["inspect","plugins","log"])on(id,()=>call(id,opts()));
    on("list",()=>call("list",{...opts(),group:el("group").value}));
    on("bridge",async()=>{if(await App.confirm("同步 WWY 桥接插件","只更新云端 wwy_launcher_bridge 目录的同名插件文件。","同步"))call("bridge",opts());});
    on("plugin",async()=>{const url=el("repo").value.trim();if(url&&await App.confirm("安装到 "+label(),url+"\n第三方插件会在云端应用重启时执行。仅安装信任的代码。","确认安装"))call("plugin",{...opts(),url});});
    on("upload",async()=>{const role=el("role").value,r=await App.api.choose_files([role==="input"?"图片与标注 (*.jpg;*.png;*.jpeg;*.webp;*.bmp;*.txt;*.json)":"模型 (*.safetensors;*.ckpt;*.pt;*.pth;*.bin;*.onnx;*.gguf;*.sft)"],true);if(r?.paths?.length)App.cloud.upload(r.paths,role);});
    on("download",()=>App.showPage("civitai"));
    on("oss-on",()=>{
      const bucket=el("bucket").value.trim(),region=el("region").value.trim(),key=el("ak").value.trim(),secret=el("sk").value.trim();
      if(!bucket||!region||!key||!secret)return fail("请填写 OSS 设置");
      el("ak").value=el("sk").value="";call("oss",{bucket,region,key,secret});
    });
    on("oss-off",()=>call("oss",{}));
    on("enable",()=>{const token=el("hf").value.trim();el("hf").value="";if(token)call("hf",{token});});
    on("disable",()=>call("hf",{token:""}));
    el("key").addEventListener("keydown",e=>{if(e.key==="Enter")el("auth").click();});
  }
})();

