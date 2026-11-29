"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const visibility = document.querySelector("#visibility");
  if (visibility) {
    const labels = new Map();
    document.querySelectorAll(".event").forEach(row => {
      labels.set(row.dataset.status, row.querySelector(".badge-state").textContent.trim());
    });
    for (const [status, label] of labels) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.setAttribute("aria-pressed", "true");
      button.onclick = () => {
        const hide = button.getAttribute("aria-pressed") === "true";
        button.setAttribute("aria-pressed", String(!hide));
        document.querySelectorAll(".event").forEach(row => {
          if (row.dataset.status === status) row.hidden = hide;
        });
        document.querySelectorAll(".hidden-day").forEach(empty => {
          empty.hidden = Boolean(empty.closest(".day").querySelector(".event:not([hidden])"));
        });
      };
      visibility.append(button);
    }
  }
  const slots = document.querySelector("#slots");
  if (slots) {
    const total = document.querySelector("#id_slots-TOTAL_FORMS");
    const hide = row => {
      row.querySelector('input[name$="-DELETE"]').checked = true;
      row.hidden = true;
      row.querySelectorAll("input:not([type=checkbox]),select").forEach(field => field.required = false);
    };
    slots.querySelectorAll('input[name$="-DELETE"]:checked').forEach(box => hide(box.closest(".slot")));
    slots.addEventListener("click", event => {
      const button = event.target.closest(".remove");
      if (button) hide(button.closest(".slot"));
    });
    document.querySelector("#add-slot").onclick = () => {
      const html = document.querySelector("#slot-template").innerHTML.replaceAll("__prefix__", total.value);
      slots.insertAdjacentHTML("beforeend", html);
      total.value = Number(total.value) + 1;
      slots.lastElementChild.querySelector("select").focus();
    };
  }
  const time = document.querySelector("#id_actual_at");
  if (time) {
    const update = () => {
      const skip = document.querySelector('input[name=status]:checked')?.value === "skipped";
      time.disabled = skip;
      time.parentElement.hidden = skip;
    };
    document.querySelectorAll('input[name=status]').forEach(r => r.onchange = update);
    update();
  }
  document.querySelector("#print")?.addEventListener("click", () => window.print());
  const data = document.querySelector("#charts");
  if (!data) return;
  const printCharts = [];
  for (const [id, traces] of Object.entries(JSON.parse(data.textContent))) {
    const el = document.getElementById(id);
    const bars = id === "statuses";
    const layout = {
      margin: {
        l: 42,
        r: 15,
        t: 14,
        b: 42
      },
      font: {
        family: "Manrope, sans-serif",
        color: "#45635b",
        size: 11
      },
      barmode: "stack",
      bargap: .38,
      showlegend: bars,
      legend: {
        orientation: "h",
        y: -.18
      },
      xaxis: {
        type: "date",
        tickformat: "%d.%m",
        ...(traces[0].x.length <= 5 ? {
          tickmode: "array",
          tickvals: traces[0].x
        } : {
          nticks: 5
        }),
        showgrid: false,
        automargin: true
      },
      yaxis: {
        rangemode: bars ? "tozero" : "normal",
        gridcolor: "#e3ebe7",
        automargin: true,
        ...(bars ? {
          tickmode: "auto",
          tickformat: "d",
          tick0: 0,
          dtick: Math.max(1, Math.ceil(Math.max(...traces.flatMap(t => t.y)) / 4))
        } : {})
      }
    };
    const ready = Plotly.newPlot(el, traces, layout, {
      responsive: true,
      displayModeBar: false,
      scrollZoom: false
    });
    if (el.closest(".charts")) {
      printCharts.push(ready.then(() => Plotly.toImage(el, {
          format: "svg",
          width: 415,
          height: 255
        }))
        .then(async src => {
          const image = new Image();
          image.alt = el.previousElementSibling.textContent;
          image.className = "print-chart";
          image.src = src;
          await image.decode();
          el.after(image);
        }));
    }
    el.on("plotly_click", e => {
      const p = e.points[0];
      const day = p.data.x[p.pointNumber].slice(0, 10);
      if (document.getElementById("day-" + day)) location.hash = "day-" + day;
    });
  }
  const print = document.querySelector("#print");
  if (print) {
    print.disabled = true;
    Promise.allSettled(printCharts).then(() => {
      print.disabled = false;
    });
  }
});
