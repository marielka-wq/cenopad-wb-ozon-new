const $ = id => document.getElementById(id);
let allProducts = [];

async function api(url) {
  const response = await fetch(url, {headers: {"Accept": "application/json"}});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || data.error || response.statusText);
  return data;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, ch => ({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
  })[ch]);
}

function formatPrice(value) {
  const number = Number(value);
  return Number.isFinite(number)
    ? number.toLocaleString("ru-RU", {maximumFractionDigits: 2}) + " ₽"
    : "Цена уточняется";
}

function productCard(product, index) {
  const image = product.image_url
    ? `<img class="product-image" src="${escapeHtml(product.image_url)}" alt="${escapeHtml(product.title)}" loading="lazy" onerror="this.closest('.product-image-wrap').classList.add('no-image');this.remove()">`
    : "";
  const quantity = Number(product.quantity ?? product.available_qty ?? 0);
  return `<article class="product-card">
    <button class="product-open" type="button" data-product-index="${index}" aria-label="Подробнее: ${escapeHtml(product.title)}">
      <div class="product-image-wrap ${image ? "" : "no-image"}">${image}<span class="image-placeholder">💜</span></div>
      <div class="product-info">
        <h3>${escapeHtml(product.title || "Товар")}</h3>
        <div class="product-price">${formatPrice(product.price_rub)}</div>
        <div class="product-stock">${quantity > 0 ? `В наличии: ${quantity} шт.` : "Наличие уточняется"}</div>
        <span class="details-link">Подробнее <span aria-hidden="true">→</span></span>
      </div>
    </button>
  </article>`;
}

function renderCatalog() {
  const query = ($("catalogSearch").value || "").trim().toLocaleLowerCase("ru");
  const filtered = allProducts.filter(product =>
    `${product.title || ""} ${product.description || ""}`.toLocaleLowerCase("ru").includes(query)
  );
  $("catalogCount").textContent = query
    ? `Найдено товаров: ${filtered.length}`
    : `Товаров в каталоге: ${allProducts.length}`;
  $("catalog").innerHTML = filtered.length
    ? filtered.map(productCard).join("")
    : `<div class="empty-state"><div>🛍️</div><h3>${query ? "Ничего не найдено" : "Пока нет товаров"}</h3><p>${query ? "Попробуй изменить поисковый запрос." : "Новые предложения скоро появятся здесь."}</p></div>`;
}

async function loadCatalog() {
  $("catalog").innerHTML = '<div class="loading-card">Загружаем каталог…</div>';
  $("catalogError").textContent = "";
  try {
    const rows = await api("/api/catalog");
    allProducts = Array.isArray(rows) ? rows : (rows.items || rows.products || []);
    renderCatalog();
  } catch (error) {
    allProducts = [];
    $("catalogCount").textContent = "Не удалось загрузить каталог";
    $("catalog").innerHTML = "";
    $("catalogError").textContent = "Ошибка загрузки каталога: " + error.message;
  }
}

function openProduct(product) {
  const image = product.image_url
    ? `<img class="modal-product-image" src="${escapeHtml(product.image_url)}" alt="${escapeHtml(product.title)}" onerror="this.style.display='none'">`
    : "";
  const quantity = Number(product.quantity ?? product.available_qty ?? 0);
  const compare = product.compare_url
    ? `<a class="primary-link" href="${escapeHtml(product.compare_url)}" target="_blank" rel="noopener noreferrer">Открыть товар / сравнить цену ↗</a>`
    : "";
  $("modalContent").innerHTML = `${image}
    <div class="modal-product-info">
      <p class="eyebrow">ЦЕНОПАД WB / OZON</p>
      <h2 id="modalTitle">${escapeHtml(product.title || "Товар")}</h2>
      <div class="modal-price">${formatPrice(product.price_rub)}</div>
      <p class="modal-stock">${quantity > 0 ? `В наличии: ${quantity} шт.` : "Наличие уточняется"}</p>
      ${product.description ? `<p class="modal-description">${escapeHtml(product.description).replace(/\n/g, "<br>")}</p>` : ""}
      ${compare}
    </div>`;
  $("productModal").hidden = false;
  document.body.classList.add("modal-open");
  $("modalClose").focus();
}

function closeModal() {
  $("productModal").hidden = true;
  document.body.classList.remove("modal-open");
}

$("catalog").addEventListener("click", event => {
  const button = event.target.closest("[data-product-index]");
  if (!button) return;
  const product = allProducts[Number(button.dataset.productIndex)];
  if (product) openProduct(product);
});
$("catalogSearch").addEventListener("input", renderCatalog);
$("refreshCatalog").addEventListener("click", loadCatalog);
$("modalClose").addEventListener("click", closeModal);
$("productModal").addEventListener("click", event => {
  if (event.target === $("productModal")) closeModal();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !$("productModal").hidden) closeModal();
});
loadCatalog();
