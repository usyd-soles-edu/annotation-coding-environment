window.aceInitAgreementResults = function() {
  function toggleRow(row) {
    var next = row.nextElementSibling;
    if (!next || !next.classList.contains("ace-expanded-row")) return;
    var expanded = !next.hidden;
    next.hidden = expanded;
    row.setAttribute("aria-expanded", expanded ? "false" : "true");
  }

  document.querySelectorAll("#agreement-results .ace-agreement-table").forEach(function(agreementTable) {
    agreementTable.addEventListener("click", function(e) {
      var row = e.target.closest(".ace-code-row");
      if (row && agreementTable.contains(row)) toggleRow(row);
    });
    agreementTable.addEventListener("keydown", function(e) {
      var row = e.target.closest(".ace-code-row");
      if (!row || e.target !== row || (e.key !== "Enter" && e.key !== " ")) return;
      e.preventDefault();
      toggleRow(row);
    });
  });

  // Column sorting
  var table = document.getElementById("per-code-table");
  if (!table) return;
  var headers = table.querySelectorAll("th.col-sortable");
  var tbody = table.querySelector("tbody");
  var sortState = {col: null, dir: null};

  // Save original order for restore
  var originalOrder = [];
  (function() {
    var children = tbody.children;
    for (var i = 0; i < children.length; i++) {
      originalOrder.push(children[i]);
    }
  })();

  headers.forEach(function(th) {
    th.querySelector("button").addEventListener("click", function() {
      var col = th.getAttribute("data-sort");
      var dir;
      if (sortState.col === col) {
        if (sortState.dir === "asc") dir = "desc";
        else if (sortState.dir === "desc") dir = null;
        else dir = "asc";
      } else {
        dir = "asc";
      }
      sortState.col = dir ? col : null;
      sortState.dir = dir;

      // Update sort icons
      headers.forEach(function(h) {
        h.setAttribute("aria-sort", h === th && dir ? (dir === "asc" ? "ascending" : "descending") : "none");
        var icon = h.querySelector(".sort-icon");
        if (icon) icon.textContent = "\u21D5";
      });
      if (dir) {
        var icon = th.querySelector(".sort-icon");
        if (icon) icon.textContent = dir === "asc" ? "\u2191" : "\u2193";
      }

      // Collapse all expanded rows
      tbody.querySelectorAll(".ace-expanded-row").forEach(function(r) {
        r.hidden = true;
      });
      tbody.querySelectorAll(".ace-code-row[aria-expanded]").forEach(function(r) {
        r.setAttribute("aria-expanded", "false");
      });

      if (!dir) {
        restoreOriginalOrder();
        return;
      }

      // Collect code rows (skip group headers, expanded rows, overall row)
      var codeRows = [];
      tbody.querySelectorAll(".ace-code-row").forEach(function(r) {
        var expandedRow = r.nextElementSibling;
        if (expandedRow && expandedRow.classList.contains("ace-expanded-row")) {
          codeRows.push({row: r, expanded: expandedRow});
        }
      });

      // Sort
      codeRows.sort(function(a, b) {
        var aVal = a.row.getAttribute("data-sort-" + col);
        var bVal = b.row.getAttribute("data-sort-" + col);
        if (col === "code") {
          return dir === "asc" ? aVal.localeCompare(bVal) : bVal.localeCompare(aVal);
        }
        aVal = parseFloat(aVal);
        bVal = parseFloat(bVal);
        return dir === "asc" ? aVal - bVal : bVal - aVal;
      });

      // Hide group headers
      tbody.querySelectorAll(".ace-group-header").forEach(function(r) {
        r.hidden = true;
      });

      // Reorder: insert sorted rows before the overall row
      var overallRow = tbody.querySelector(".ace-overall-row");
      const fragment = document.createDocumentFragment();
      codeRows.forEach(function(item) {
        fragment.append(item.row, item.expanded);
      });
      tbody.insertBefore(fragment, overallRow);
    });
  });

  function restoreOriginalOrder() {
    const fragment = document.createDocumentFragment();
    originalOrder.forEach(function(row) {
      row.hidden = row.classList.contains("ace-expanded-row");
      fragment.appendChild(row);
    });
    tbody.appendChild(fragment);
    tbody.querySelectorAll(".ace-group-header").forEach(function(r) {
      r.hidden = false;
    });
  }
};
