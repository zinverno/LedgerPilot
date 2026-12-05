const requestId = crypto.randomUUID();
const panel = document.querySelector("#series");
const mode = document.querySelector("#phase");
const boxes = [...document.querySelectorAll("input.strategy")];
const statusLine = document.querySelector("#bench-status");
const start = document.querySelector("#start-bench");
function config() {
  const phase = mode.value;
  return {request_id:requestId,phase, strategies:boxes.filter(b=>b.checked).map(b=>b.value), repeats:Number(document.querySelector("#repeats")?.value||1),
    cap:phase==="offline"?"0":document.querySelector("#cap").value, confirmed:document.querySelector("#confirmed")?.checked||false};
}
function sync() {
  const c=config();
  document.querySelector("#strategy-count").textContent=c.strategies.length;
  start.disabled= !c.strategies.length || (c.phase==="offline" ? c.strategies.join()!=="Rules Only" : !c.confirmed || Number(c.cap)<=0);
}
try {
  const saved=JSON.parse(localStorage.getItem("lp.benchmark.strategies"));
  if(Array.isArray(saved)) boxes.forEach(b=>b.checked=saved.includes(b.value));
} catch {}
document.addEventListener("input",()=>{sync();document.querySelector("#forecast").textContent="—";try{localStorage.setItem("lp.benchmark.strategies",JSON.stringify(config().strategies));}catch{}});
mode.addEventListener("change",()=>{for(const b of boxes) b.checked=mode.value==="pilot"?["Economy","Balanced","Premium"].includes(b.value):mode.value==="live"||b.value==="Rules Only";sync();});
async function act(button,url,data) {
  button.disabled=true;
  try {return await ConsoleUI.post("/api/benchmark/"+url,data);}
  catch(e){statusLine.textContent=e.message;return null;}
  finally{button.disabled=false;sync();}
}
document.querySelector("#estimate").onclick=async e=>{const r=await act(e.currentTarget,"forecast",config());if(r)document.querySelector("#forecast").textContent=Number(r.rub).toLocaleString("ru",{maximumFractionDigits:4})+" ₽";};
start.onclick=async()=>{const r=await act(start,"series",config());if(r)location.search=new URLSearchParams({selected:r.series});};
for(const name of ["stop","resume"]){const b=document.querySelector("#"+name+"-bench");if(b)b.onclick=async()=>{if(await act(b,panel.dataset.id+"/"+name,{}))location.reload();};}
sync();
if(["running","ready"].includes(panel.dataset.state))setTimeout(()=>{if(!document.querySelector("details[open]")&&!document.querySelector("#settings :focus"))location.reload();},3500);
