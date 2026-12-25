const $ = id => document.getElementById(id);
async function api(url, options={}) {
  const r = await fetch(url, options);
  const data = await r.json().catch(()=>({}));
  if(!r.ok) throw new Error(data.detail || data.error || r.statusText);
  return data;
}
$("create").onclick = async () => {
  $("result").textContent = "Создаю...";
  try {
    const secret = $("secret").value;
    const data = await api("/api/admin/products", {
      method:"POST", headers:{"Content-Type":"application/json","X-Admin-Secret":secret},
      body:JSON.stringify({title:$("title").value,description:$("description").value,
        price_rub:Number($("price").value),quantity:Number($("qty").value),
        image_url:$("image").value||null,compare_url:$("compare").value||null})
    });
    const id = data.product.id;
    const publish = await api(`/api/admin/products/${id}/publish`, {
      method:"POST",headers:{"X-Admin-Secret":secret}
    });
    $("result").textContent = publish.ok ? `Товар №${id} опубликован в MAX.` :
      `Товар №${id} создан, но публикация не прошла: ${publish.error||"ошибка"}`;
    loadCatalog();
  } catch(e) {$("result").textContent = "Ошибка: "+e.message;}
};
$("refresh").onclick = loadCatalog;
async function loadCatalog(){
  try{
    const rows=await api("/api/catalog");
    $("catalog").innerHTML=rows.map(p=>`<div class="item">${p.image_url?`<img src="${escapeHtml(p.image_url)}">`:""}
      <strong>${escapeHtml(p.title)}</strong><div>${Number(p.price_rub).toLocaleString("ru-RU")} ₽</div>
      <div class="muted">Свободно: ${escapeHtml(p.quantity)} шт.</div></div>`).join("") || "<p>Пока нет опубликованных товаров.</p>";
  }catch(e){$("catalog").textContent="Ошибка загрузки: "+e.message;}
}
function escapeHtml(s){return String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
$("sendPost").onclick=async()=>{
  $("postResult").textContent="Отправляю...";
  try{
    await api("/api/admin/posts",{method:"POST",
      headers:{"Content-Type":"application/json","X-Admin-Secret":$("secret").value},
      body:JSON.stringify({text:$("postText").value})});
    $("postResult").textContent="Пост отправлен в тестовую группу.";
  }catch(e){$("postResult").textContent="Ошибка: "+e.message;}
};
loadCatalog();
