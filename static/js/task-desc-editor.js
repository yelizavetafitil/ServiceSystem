(function () {
  function closestForm(node) {
    return node && node.closest ? node.closest("form") : null;
  }

  function cleanHtml(root) {
    var allowed = { B: 1, STRONG: 1, I: 1, EM: 1, U: 1, UL: 1, OL: 1, LI: 1, P: 1, BR: 1, DIV: 1 };
    var clone = root.cloneNode(true);
    var nodes = clone.querySelectorAll("*");
    for (var i = nodes.length - 1; i >= 0; i--) {
      var el = nodes[i];
      if (!allowed[el.tagName]) {
        var parent = el.parentNode;
        while (el.firstChild) parent.insertBefore(el.firstChild, el);
        parent.removeChild(el);
        continue;
      }
      while (el.attributes.length) el.removeAttribute(el.attributes[0].name);
    }
    return clone.innerHTML;
  }

  function sync(box, force) {
    var area = box.querySelector(".task-wysiwyg-area");
    var source = box.querySelector(".task-wysiwyg-source");
    if (!area || !source) return;
    if (!force && !box.dataset.dirty) return;
    var html = area.innerHTML.replace(/\u00a0/g, " ").trim();
    if (!html || html === "<br>" || html === "<div><br></div>" || html === "<p><br></p>") {
      source.value = "";
      return;
    }
    source.value = cleanHtml(area);
  }

  document.querySelectorAll("[data-task-wysiwyg]").forEach(function (box) {
    var area = box.querySelector(".task-wysiwyg-area");
    if (!area) return;
    area.addEventListener("input", function () {
      box.dataset.dirty = "1";
      sync(box, true);
    });
    box.querySelectorAll("[data-cmd]").forEach(function (btn) {
      btn.addEventListener("mousedown", function (e) {
        e.preventDefault();
      });
      btn.addEventListener("click", function () {
        area.focus();
        document.execCommand(btn.getAttribute("data-cmd"), false, null);
        box.dataset.dirty = "1";
        sync(box, true);
      });
    });
    var form = closestForm(box);
    if (form && !form.dataset.wysiwygBound) {
      form.dataset.wysiwygBound = "1";
      form.addEventListener("submit", function () {
        form.querySelectorAll("[data-task-wysiwyg]").forEach(function (item) {
          sync(item, true);
        });
      });
    }
  });
})();
