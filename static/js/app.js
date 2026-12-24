/* Small page behaviours. The security policy blocks scripts written inside pages,
   so every button behaviour lives here and is attached by a data attribute. */
(function () {
  "use strict";

  function markForm() {
    return document.getElementById("attendance-mark-form");
  }

  function choose(row, value) {
    var input = row.querySelector('input[value="' + value + '"]');
    if (input) input.checked = true;
  }

  function updateMarkCount() {
    var form = markForm();
    var note = document.querySelector("[data-mark-count]");
    if (!form || !note) return;
    var rows = form.querySelectorAll(".mark-row");
    var left = 0;
    rows.forEach(function (row) {
      if (!row.querySelector("input:checked")) left += 1;
    });
    note.textContent = left
      ? left + " of " + rows.length + " students left to mark"
      : "All " + rows.length + " students are marked";
  }

  document.addEventListener("click", function (event) {
    var target = event.target.closest(
      "[data-print],[data-back],[data-mark-all],[data-mark-rest],[data-close-editor],[data-ask]"
    );
    if (!target) return;
    if (target.hasAttribute("data-print")) {
      window.print();
    } else if (target.hasAttribute("data-ask")) {
      var box = document.getElementById("question");
      if (box) {
        box.value = target.textContent.trim();
        box.focus();
      }
    } else if (target.hasAttribute("data-back")) {
      if (window.history.length > 1) {
        event.preventDefault();
        window.history.back();
      }
    } else if (target.hasAttribute("data-close-editor")) {
      var editor = document.getElementById("tt-editor");
      if (editor) {
        event.preventDefault();
        editor.innerHTML = "";
      }
    } else {
      var form = markForm();
      if (!form) return;
      var all = target.getAttribute("data-mark-all");
      var rest = target.getAttribute("data-mark-rest");
      form.querySelectorAll(".mark-row").forEach(function (row) {
        if (all) choose(row, all);
        else if (!row.querySelector("input:checked")) choose(row, rest);
      });
      updateMarkCount();
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    var close = document.querySelector("#tt-editor [data-close-editor]");
    if (close) close.click();
  });

  document.addEventListener("submit", function (event) {
    var button = event.submitter;
    var question = button && button.getAttribute("data-confirm");
    if (question && !window.confirm(question)) event.preventDefault();
  });

  document.addEventListener("change", function (event) {
    updateMarkCount();
    if (event.target.hasAttribute("data-autosubmit")) event.target.form.submit();
  });
  updateMarkCount();
})();
