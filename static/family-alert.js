"use strict";

(() => {
  const form = document.getElementById("family-roles");
  const { responsible, backup } = form.elements;
  function updateRoles() {
    if (responsible.value === backup.value) backup.value = "";
    for (const [field, other] of [[responsible, backup], [backup, responsible]]) {
      for (const option of field.options) {
        option.disabled = option.value !== "" && option.value === other.value;
      }
    }
  }
  form.addEventListener("change", updateRoles);
  window.addEventListener("pageshow", updateRoles);
  updateRoles();
})();
