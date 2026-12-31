"use strict";
const el = id => document.getElementById(id);
const base = "/v1/harness/";
let connection = null, page = 1, selected = "", data, pending, busy = false, fetching = false;
const title = text => text[0].toUpperCase() + text.slice(1);
const node = (tag, cls, text) => {
  const element = document.createElement(tag);
  element.className = cls;
  if (text != null) element.textContent = text;
  return element;
};
const stamp = ts => ts ? new Date(ts).toLocaleTimeString([], {hour12:false}) : "—";
const date = ts => ts ? new Date(ts).toLocaleString() : "—";
const duration = n => n == null ? "—" : [Math.floor(n/3600), Math.floor(n/60)%60, n%60].map(x=>String(x).padStart(2,"0")).join(":");
const short = id => id.slice(-8);
const memory = bytes => bytes == null ? "Unknown" : Math.round(bytes/1048576).toLocaleString()+" MiB";
const nameOf = r => r.external ? "Standalone" : r.model.replace("harness-api-","").split("-").map(title).join(" ");
let keyTimer, keyRequest=0;
function hideKey(){
  ++keyRequest;
  clearTimeout(keyTimer);
  el("key-value").textContent="";
  el("key-status").textContent="";
  el("copy-key").disabled=true;
  if(el("key-dialog").open) el("key-dialog").close();
}
el("hide-key").onclick=hideKey;
el("key-dialog").oncancel=hideKey;
document.addEventListener("visibilitychange",()=>{if(document.hidden)hideKey();});
window.addEventListener("pagehide",hideKey);
el("show-key").onclick=async()=>{
  if(connection?.mode!=="launcher" || document.hidden) return;
  const request=++keyRequest;
  el("key-status").textContent="Loading…";
  el("key-dialog").showModal();
  try{
    const result=await api(base+"dashboard/client-key/reveal",{});
    if(request!==keyRequest || document.hidden) return;
    el("key-value").textContent=result.api_key;
    el("copy-key").disabled=false;
    el("key-status").textContent="Hides after 30 seconds";
    keyTimer=setTimeout(hideKey,30000);
  }catch{
    if(request===keyRequest) el("key-status").textContent="Key unavailable. Check .env and key setup.";
  }
};
el("copy-key").onclick=async()=>{
  const request=keyRequest;
  if(!el("key-value").textContent || document.hidden) return;
  try{
    await navigator.clipboard.writeText(el("key-value").textContent);
    if(request===keyRequest) el("key-status").textContent="Copied to clipboard";
  }catch{
    if(request===keyRequest) el("key-status").textContent="Select the key to copy it manually.";
  }
};
function connected(text, ok) {
  const launcher=connection?.mode==="launcher";
  el("show-key").hidden=!launcher || !ok;
  if(!ok) hideKey();
  if(launcher) el("access").textContent=ok?"Local · Connected":"Local";
  el("link").hidden=launcher && ok;
  el("link").textContent=text;
  el("link").className=ok?"":"stale";
}
function signOut() {
  connection=null; data=null; pending=null; selected=""; page=1;
  el("confirm").close(); el("drawer").close();
  for (const id of ["rows","details","events","stats","review","actions","title","question","notice"]) el(id).replaceChildren();
  el("board").hidden=el("logout").hidden=true;
  el("profile").textContent="";
  el("access").hidden=true;
  el("verification").hidden=true;
  el("phrase").textContent="";
  el("signin").hidden=false;
  connected("Pairing required",false);
}
// Only a non-exportable signing key lives in IndexedDB. There is no local
// session cookie or bearer credential to reuse at another localhost port.
function browserKey(value) {
  return new Promise((resolve,reject)=>{
    const open=indexedDB.open("harness-dashboard",1);
    open.onupgradeneeded=()=>open.result.createObjectStore("browser");
    open.onerror=()=>reject(open.error);
    open.onblocked=()=>reject(new Error("Close other dashboard tabs and try again."));
    open.onsuccess=()=>{
      const db=open.result;
      try {
        const tx=db.transaction("browser",value?"readwrite":"readonly");
        const store=tx.objectStore("browser");
        const op=value?store.put(value,"identity"):store.get("identity");
        tx.oncomplete=()=>resolve(op.result);
        tx.onabort=()=>reject(tx.error);
      }catch(error){reject(error);}
      finally{db.close();}
    };
  });
}

const binary64=buffer=>btoa(String.fromCharCode(...new Uint8Array(buffer)));
async function signedProof(identity,target) {
  const packet=await api("/dashboard/local/challenge",{target,public_key:identity.publicKey},null);
  const message=["Harness API local dashboard v1",location.origin,target,packet.challenge].join("\n");
  const signature=await crypto.subtle.sign({name:"ECDSA",hash:"SHA-256"},
    identity.privateKey,new TextEncoder().encode(message));
  return {proof:packet.challenge+"."+binary64(signature),phrase:packet.phrase};
}

async function api(path, body, access=connection) {
  const headers = {};
  if(body) {
    headers["Content-Type"]="application/json";
    if(access?.csrf) headers["X-CSRF-Token"]=access.csrf;
    headers["Idempotency-Key"]=crypto.randomUUID();
  }
  if(access?.mode==="launcher") headers["X-Harness-Local-Dashboard"]="1";
  if(access?.identity){
    const signed=await signedProof(access.identity,path.split("?")[0]);
    headers["X-Harness-Local-Proof"]=signed.proof;
  }
  const setup=path.startsWith("/dashboard/local/");
  const local=setup || access?.mode==="launcher" || access?.mode==="local";
  const response=await fetch(path,{method:body?"POST":"GET",headers,body:JSON.stringify(body),
    mode:"same-origin",referrerPolicy:"same-origin",redirect:"error",
    credentials:local?"omit":"same-origin",cache:"no-store",
    signal:AbortSignal.timeout(body && (!setup || path.endsWith("/enroll"))?145000:6500)});
  if(connection && (access===connection || setup) &&
      (response.status===401 || (local && response.status===403))) signOut();
  const result=await response.json();
  if(!response.ok) throw new Error(result.error?.message||"Request failed");
  return result;
}
function timeline(row) {
  const line=node("span","timeline");
  row.timeline.forEach((s,i)=>{
    const bar=node("i",s);
    bar.title=title(s)+" · "+(29-i)+" min ago";
    line.append(bar);
  });
  return line;
}
function statusLabel(r) {
  return r.status==="waiting" && r.waiting_for ? "Waiting for "+r.waiting_for : title(r.status);
}
function describe(r) {
  const dl=node("dl","");
  const fields = {Identifier:r.id,Status:statusLabel(r),Started:date(r.started_at),Stopped:date(r.stopped_at),
    Elapsed:duration(r.elapsed_seconds)};
  if(r.external) fields.Activity="Unknown · read-only terminal";
  else Object.assign(fields,{Model:r.model,Session:r.session_id,Run:r.run_id,Work:r.run_status,
    Mode:r.mode,Queued:r.queued,"Idle deadline":date(r.idle_deadline_at),
    Shutdown:r.last_shutdown_reason,Recovery:r.recovery_outcome});
  if(r.waiting_for) fields.Worker=r.session_id?"Active":"Stopped";
  if(r.wait_expires_at) fields["Wait expires"]=date(r.wait_expires_at);
  if(r.session_pool) fields.Pool=title(r.session_pool);
  if(r.session_id) Object.assign(fields,{Lifecycle:r.automatic_cleanup?"Single-use":"Interactive",
    "Worker memory":memory(r.memory_bytes),Reclaimable:r.reclaimable?"Yes":"No"});
  if(r.cleanup_failed) fields.Cleanup="Failed · retry Stop";
  if(r.search_mode) fields["Web research"]=r.search_mode+" · "+r.search_status;
  for(const [k,v] of Object.entries(fields))dl.append(node("dt","",k),node("dd","",v??"—"));
  el("title").textContent=nameOf(r)+" · "+short(r.id);
  el("details").replaceChildren(dl,timeline(r));
  const actions=el("actions");
  actions.replaceChildren();
  for(const action of r.actions) {
    const b=node("button","",title(action));
    b.dataset.action=action;
    b.onclick=()=>prepare(r,action);
    b.disabled=busy;
    actions.append(b);
  }
  if(!r.actions.length)actions.append(node("span","dim",r.external?"Observed only":"No controls available in this state or with your permissions."));
}
function render() {
  const focusedRow=document.activeElement?.dataset?.row;
  const focusedAction=document.activeElement?.dataset?.action;
  el("profile").textContent=data.profile.toUpperCase()+" / "+(data.simulation?"Simulation":"Live");
  el("asof").textContent="Updated "+stamp(data.as_of);
  el("observer").textContent=data.host_monitoring===false?"Host monitoring unavailable":"Last 24 hours";
  const cap=data.capacity, panel=el("capacity");
  panel.hidden=!cap;
  panel.replaceChildren();
  if(cap) {
    const partial=cap.memory_sample_count<cap.occupied && cap.memory_sample_count>0;
    panel.append(node("strong","","Sessions "+cap.occupied+" / "+cap.total+" occupied · "+cap.available+" free"),
      node("span","","Ordinary "+cap.ordinary+" / "+cap.ordinary_limit),
      node("span","","Visual "+cap.visual+" · "+cap.reserved_used+" / "+cap.reserved+" reserved · "+cap.borrowed+" borrowed"),
      node("span","","Executing "+cap.executing+" / "+cap.concurrent_limit),
      node("span","memory","Worker memory "+memory(cap.memory_bytes)+(partial?" (partial)":"")));
  }
  el("stats").replaceChildren(...["running","working","idle","paused","waiting","external"].map(s=>{
    const tile=node("div","stat "+s);
    tile.append(node("span","stat-name",s==="external"?"Standalone":title(s)),node("strong","",data.counts[s]));
    return tile;
  }));
  const pages=Math.max(1,Math.ceil(data.total/data.limit));
  el("total").textContent=String(data.total);
  el("page").textContent=page+" / "+pages;
  el("prev").disabled=page===1;
  el("next").disabled=page>=pages;
  const rows=el("rows");
  rows.replaceChildren();
  for(const r of data.data) {
    const row=node("button","row");
    row.dataset.row=r.id;
    const name=node("span","name",nameOf(r));
    name.append(node("span",r.session_pool==="visual"?"visual-id":"id",
      (r.session_pool==="visual"?"Visual · ":"")+short(r.id)));
    row.append(name,node("span","badge "+r.status,statusLabel(r)),node("span","number",stamp(r.started_at)),
      node("span","number",duration(r.elapsed_seconds)),node("span","number",duration(r.idle_remaining_seconds)),
      timeline(r),node("span","dim","›"));
    row.onclick=()=>{ selected=r.id; el("notice").textContent="";describe(r); el("drawer").showModal(); };
    rows.append(row);
    if(focusedRow===r.id)row.focus({preventScroll:true});
    if(selected===r.id && el("drawer").open)describe(r);
  }
  if(focusedAction) {
    for (const button of el("actions").children) {
      if(button.dataset.action===focusedAction) button.focus({preventScroll:true});
    }
  }
  if(!data.total) rows.append(node("div","empty","No recent harnesses. Start a conversation to see activity here."));
  if(selected && !data.data.some(r=>r.id===selected)) {
    el("actions").replaceChildren();
    el("notice").textContent="This row has moved. Close and reselect it.";
  }
  el("events").replaceChildren(...data.recent.slice(0,3).map(e=>{
    const row=node("div","entry");
    row.append(node("time","",stamp(e.at)),node("span","id",short(e.id)),
      node("span","",e.event.replaceAll("."," ").replaceAll("_"," ")+(e.reason?" · "+e.reason:"")));
    return row;
  }));
}
async function refresh() {
  if(!connection||fetching||busy)return;
  const current=connection;
  fetching=true;
  try {
    const size=Math.max(2,Math.min(8,Math.floor((innerHeight-355)/Math.max(41,innerHeight*.062))));
    const result=await api(base+"dashboard?page="+page+"&limit="+size);
    if(connection!==current||busy||result.page!==page)return;
    data=result;
    if(page>1 && !result.data.length){page=1;return;}
    render(); connected("Connected",true);
  }catch{
    if(connection===current){
      connected("Disconnected · stale",false);
      el("actions").replaceChildren();
      el("confirm").close();
      for(const b of el("rows").querySelectorAll("button")) b.disabled=true;
    }
  }finally{fetching=false;}
}
async function prepare(r, action) {
  if(!connection?.csrf)return;
  busy=true;describe(r);el("notice").textContent="";
  try {
    const run=["pause","cancel","resume"].includes(action);
    const url=base+(run?"runs/"+r.run_id:"sessions/"+r.id);
    const payload={};
    let explanation={pause:"Interrupt this turn and preserve progress for review.",resume:"Continue work from the saved state.",
      cancel:"End this run. This cannot undo previous changes.",stop:"Release this terminal and keep the conversation.",
      start:"Restore the conversation without sending a prompt.",restart:"Replace the terminal and restore the conversation."}[action];
    if(action==="resume"){
      const check=await api(url+"/recovery");
      if(check.uncertain||check.changes.length){
        explanation="Only confirm after checking external effects and all changed files. Confirming marks them reconciled.\n\n"+
          check.changes.map(x=>x.path+"\n"+(x.before||"new")+" → "+(x.after||"removed")).join("\n");
        payload.side_effects_reconciled=true;
        payload.workspace_digest=check.workspace_digest;
      }
    }
    pending={url:url+"/"+action,payload};
    el("question").textContent=title(action)+" "+nameOf(r)+" · "+short(r.id)+"?";
    el("review").textContent=explanation;
    el("confirm").showModal();
  }catch(e){el("notice").textContent=e.message;busy=false;refresh();}
}
el("apply").onclick=async()=>{
  if(!pending)return;
  const job=pending;pending=null;
  el("apply").disabled=true;
  try { await api(job.url,job.payload);el("notice").textContent="Action accepted."; }
  catch(e){el("notice").textContent=e.message;}
  finally{el("apply").disabled=false;el("confirm").close();busy=false;refresh();}
};
el("confirm").oncancel=e=>{if(!pending)e.preventDefault();};
el("confirm").onclose=()=>{pending=null;busy=false;refresh();};
el("back").onclick=()=>{if(pending)el("confirm").close();};
el("close").onclick=()=>el("drawer").close();
el("drawer").onclose=()=>{selected="";};
el("prev").onclick=()=>{if(!fetching){page--;refresh();}};
el("next").onclick=()=>{if(!fetching){page++;refresh();}};
el("logout").onclick=async()=>{
  try{
    if(connection?.mode==="paired") await api("/dashboard/logout",{});
    signOut();
    await offerEnrollment();
  }catch{connected("Sign out failed",false);}
};
async function connect(mode="paired",identity=null){
  const session=await api("/dashboard/session",undefined,{mode,identity});
  if(session.mode!==mode) throw new Error("Unexpected dashboard access mode.");
  connection={mode,identity,csrf:session.csrf};
  const local=mode!=="paired";
  el("signin").hidden=true;
  el("logout").hidden=el("board").hidden=el("access").hidden=false;
  el("access").textContent=mode==="launcher"?"Local":identity?"Local · Read-only":"Remote · Paired";
  el("access").className=local?"local":"";
  el("logout").textContent=local?"Disconnect":"Sign out";
  el("logout").title=local?"Disconnect this tab. Reload to reconnect.":"End the paired session";
  await refresh();
}
el("login").onsubmit=async e=>{
  e.preventDefault();el("login-error").textContent="";
  const code=el("code").value;el("code").value="";
  try{await api("/dashboard/login",{code});await connect();}
  catch(error){el("login-error").textContent=error.message;}
};
function localCapable(){
  try {
    return globalThis.location?.hostname==="localhost" && globalThis.isSecureContext &&
      globalThis.crypto?.subtle && globalThis.indexedDB;
  }catch{ return false; }
}
async function offerEnrollment(){
  el("enrollment").hidden=true;
  if(!localCapable())return;
  try{
    const status=await api("/dashboard/local/status",{});
    el("enrollment").hidden=!status.enrollment;
    if(status.enrollment)connected("Local setup",true);
  }catch{ /* Keep pairing available when the connection is ineligible. */ }
}
el("trust").onclick=async()=>{
  el("login-error").textContent="";
  el("trust").disabled=true;
  el("login").hidden=true;
  try{
    const keys=await crypto.subtle.generateKey({name:"ECDSA",namedCurve:"P-256"},false,["sign","verify"]);
    const publicKey=binary64(await crypto.subtle.exportKey("raw",keys.publicKey));
    const identity={privateKey:keys.privateKey,publicKey};
    await browserKey(identity);
    const {proof,phrase}=await signedProof(identity,"enroll");
    el("phrase").textContent=phrase;
    el("trust").hidden=true;
    el("verification").hidden=false;
    await api("/dashboard/local/enroll",{proof});
    await connect("local",identity);
  }catch(error){
    signOut();
    el("login-error").textContent=error.message || "Could not enroll this browser. Check browser storage and try again.";
    await offerEnrollment();
  }finally{
    el("login").hidden=el("trust").hidden=el("trust").disabled=false;
    el("phrase").textContent="";
    el("verification").hidden=true;
  }
};
async function start(){
  if(location.hostname==="localhost" && location.protocol==="https:"){
    try{
      await connect("launcher");
      return;
    }catch{ /* Standalone servers and ineligible connections use the existing sign-in flow. */ }
  }
  if(localCapable()){
    try{
      const identity=await browserKey();
      if(identity){
        await connect("local",identity);
        return;
      }
    }catch{ /* A cleared key or revoked enrollment falls back to pairing. */ }
  }
  try{await connect();}
  catch{signOut();await offerEnrollment();}
}
start();
setInterval(refresh,2000);
