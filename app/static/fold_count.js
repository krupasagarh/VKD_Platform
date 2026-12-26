(function () {
  function refresh(fold) {
    var name = fold.getAttribute("data-fold-name");
    if (!name) return;
    var boxes = fold.querySelectorAll('input[type="checkbox"][name="' + name + '"]');
    var on = 0;
    boxes.forEach(function (box) {
      if (box.checked) on += 1;
    });
    var label = fold.querySelector(":scope > summary [data-fold-count-label]");
    if (label) label.textContent = on + " of " + boxes.length + " on";
  }

  document.querySelectorAll("[data-fold-count]").forEach(function (fold) {
    fold.addEventListener("change", function () {
      refresh(fold);
      var parent = fold.parentElement && fold.parentElement.closest("[data-fold-count]");
      if (parent) refresh(parent);
    });
    refresh(fold);
  });
})();
