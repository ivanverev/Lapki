"use strict";

function protectSaveButton(button) {
  button.dataset.saveLabel = button.textContent;
  button.form.addEventListener("submit", event => {
    if (event.defaultPrevented) return;
    if (button.disabled) {
      event.preventDefault();
      return;
    }
    button.disabled = true;
    button.textContent = "Сохранение…";
  });
}

window.addEventListener("pageshow", () => {
  document.querySelectorAll("button[data-save-label]").forEach(button => {
    if (!button.closest("#intake-card")) button.disabled = false;
    button.textContent = button.dataset.saveLabel;
  });
});

function restoreFormToken(field, key) {
  // При возврате назад браузер может восстановить текст в заново загруженной форме.
  // В истории сохраняем только идентификатор этой формы.
  const previous = history.state?.[key];
  if (previous && performance.getEntriesByType("navigation")[0]?.type === "back_forward") {
    field.value = previous;
  } else {
    history.replaceState({ ...history.state, [key]: field.value }, "");
  }
}

function setupCalendarFilters(data) {
  const pet = document.querySelector("#id_pet");
  const course = document.querySelector("#id_course");
  const options = JSON.parse(data.textContent);
  function updateCourses() {
    const selected = course.value;
    course.options.length = 1;
    for (const option of options) {
      if (!pet.value || String(option.pet) === pet.value) {
        course.add(new Option(option.label, option.id, false, String(option.id) === selected));
      }
    }
  }
  pet.addEventListener("change", updateCourses);
  window.addEventListener("pageshow", updateCourses);
}

function chartPalette(traces, dark) {
  const styles = getComputedStyle(document.documentElement);
  const color = name => styles.getPropertyValue("--" + name).trim();
  const light = { taken: "#278474", skipped: "#c05e4a", due: "#eab24d", invalid: "#8065ad", primary: "#197965" };
  return {
    text: dark ? color("muted") : "#45635b",
    grid: dark ? color("line") : "#e3ebe7",
    series: traces.map(({ uid = "primary" }) => dark ? color(uid === "invalid" ? "lilac" : uid) : light[uid])
  };
}

function setupForms(root) {
  root.querySelectorAll("button[data-save]").forEach(protectSaveButton);
  const time = root.querySelector("#id_actual_at");
  if (!time) return;
  const update = () => {
    const skip = root.querySelector('input[name=status]:checked')?.value === "skipped";
    time.disabled = skip;
    time.parentElement.hidden = skip;
  };
  root.querySelectorAll('input[name=status]').forEach(r => r.onchange = update);
  update();
}

document.addEventListener("intake:updated", event => setupForms(event.target));
document.addEventListener("DOMContentLoaded", () => {
  setupForms(document);
  const customSpecies = document.querySelector("#id_custom_species");
  if (customSpecies) {
    const species = customSpecies.form.elements.species;
    const updateSpecies = () => {
      const other = species.value === "other";
      customSpecies.parentElement.hidden = !other;
      customSpecies.disabled = !other;
      customSpecies.required = other;
    };
    species.addEventListener("change", updateSpecies);
    window.addEventListener("pageshow", updateSpecies);
    updateSpecies();
  }
  const submissionId = document.querySelector('input[name="submission_id"]');
  if (submissionId) restoreFormToken(submissionId, "submissionId");
  const petRevision = document.querySelector('[data-view="edit_pet"] input[name="revision"]');
  if (petRevision) restoreFormToken(petRevision, "petRevision");
  const observationRevision = document.querySelector('[data-view="edit_observation"] input[name="revision"]');
  if (observationRevision) restoreFormToken(observationRevision, "observationRevision");
  const courses = document.querySelector("#calendar-courses");
  if (courses) setupCalendarFilters(courses);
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
  const grid = document.querySelector(".month-grid");
  if (grid) {
    const dialog = document.querySelector("#day-list");
    const compact = () => {
      for (const cell of grid.querySelectorAll(".month-day")) {
        const more = cell.querySelector(".more");
        const links = [...cell.querySelectorAll(".appointment")];
        links.forEach(link => link.style.removeProperty("display"));
        const visible = links.filter(link => !link.hidden);
        more.hidden = true;
        if (!visible.length) continue;
        const room = cell.clientHeight - cell.querySelector(".entries").offsetTop - 2;
        const height = visible[0].offsetHeight;
        if (visible.length * height <= room) continue;
        const count = Math.max(0, Math.floor((room - 24) / height));
        visible.slice(count).forEach(link => link.style.display = "none");
        more.textContent = "Ещё " + (visible.length - count);
        more.hidden = false;
        more.onclick = () => {
          dialog.querySelector("h2").textContent = cell.querySelector(".number").ariaLabel;
          dialog.querySelector(".day-links").replaceChildren(...visible.map(link => {
            const item = document.createElement("a");
            item.href = link.href;
            item.textContent = link.title;
            return item;
          }));
          dialog.showModal();
        };
      }
    };
    dialog.onclick = e => {
      const r = dialog.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dialog.close();
    };
    visibility.addEventListener("click", compact);
    new ResizeObserver(compact).observe(grid);
    window.addEventListener("resize", compact);
    compact();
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
  document.querySelector("#print")?.addEventListener("click", () => window.print());
  const data = document.querySelector("#charts");
  if (!data) return;
  const printCharts = [];
  for (const [id, traces] of Object.entries(JSON.parse(data.textContent))) {
    const el = document.getElementById(id);
    const bars = id === "statuses";
    const palette = () => chartPalette(traces, document.documentElement.dataset.bsTheme === "dark");
    // Plot positions use UTC. Label selected observations in the report's time zone.
    const ticks = [];
    if (!bars) {
      const { x, customdata } = traces[0];
      const first = Date.parse(x[0]);
      const span = Date.parse(x.at(-1)) - first;
      x.forEach((value, i) => {
        const position = span ? (Date.parse(value) - first) / span : 0;
        if (ticks.length && (position - ticks.at(-1).position < .14 ||
            (i < x.length - 1 && position > .86))) return;
        ticks.push({ position, value, label: customdata[i].replaceAll(" ", "<br>") });
      });
    }
    const layout = colors => ({
      paper_bgcolor: "transparent",
      plot_bgcolor: "transparent",
      colorway: colors.series,
      margin: {
        l: 42,
        r: 15,
        t: 14,
        b: 42
      },
      font: {
        family: "Manrope, sans-serif",
        color: colors.text,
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
        ...(!bars ? {
          tickmode: "array",
          tickvals: ticks.map(t => t.value),
          ticktext: ticks.map(t => t.label),
          tickangle: "auto"
        } : traces[0].x.length <= 5 ? {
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
        gridcolor: colors.grid,
        zerolinecolor: colors.grid,
        automargin: true,
        ...(bars ? {
          tickmode: "auto",
          tickformat: "d",
          tick0: 0,
          dtick: Math.max(1, Math.ceil(Math.max(...traces.flatMap(t => t.y)) / 4))
        } : {})
      }
    });
    const ready = Plotly.newPlot(el, traces, layout(palette()), {
      responsive: true,
      displayModeBar: false,
      scrollZoom: false
    });
    document.addEventListener("themechange", () => {
      const next = palette();
      Plotly.relayout(el, {
        colorway: next.series,
        "font.color": next.text,
        "yaxis.gridcolor": next.grid,
        "yaxis.zerolinecolor": next.grid
      });
    });
    // Export a light, fixed-size SVG for printing, independent of the screen theme.
    const figure = { data: traces, layout: layout(chartPalette(traces, false)) };
    printCharts.push(ready.then(() => Plotly.toImage(figure, {
        format: "svg",
        width: el.closest(".charts") ? 415 : 720,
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
    el.on("plotly_click", e => {
      const p = e.points[0];
      const day = (p.data.ids?.[p.pointNumber] ?? p.data.x[p.pointNumber]).slice(0, 10);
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
