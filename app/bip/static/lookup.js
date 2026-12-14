// The Company and Sector pages with nothing chosen: Home's lookup, for companies or for sectors (bip/ui.py lookup).
export default function (component) {
  const { data, parentElement } = component;
  let form = parentElement.querySelector(".dk-lookup");
  if (form) { form.data = data; form.drawRecent(); return; }
  parentElement.insertAdjacentHTML("beforeend", `<div class="bip-lookup">${bip.lookupForm(data.label, data.placeholder)}</div>`);
  form = parentElement.querySelector(".dk-lookup");
  form.data = data;
  const draw = form.drawRecent = () => {
    if (!form.isConnected) { removeEventListener("bip-store", draw); return; }   // the page was left
    recentChips();
  };
  const recentChips = bip.wireLookup(form, () => form.data);
  draw();
  addEventListener("bip-store", draw);
}
