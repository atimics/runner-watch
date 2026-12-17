(() => {
  const base = "/research/metalex-revenue/evidence/";
  const money = value => value.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const dollars = value => "$" + value.toLocaleString("en-US", {maximumFractionDigits: 0});
  const green = "var(--green)", amber = "var(--amber)", blue = "#8fb7e4", lilac = "#c5addf";

  function node(parent, tag, cls, label) {
    const el = document.createElement(tag);
    if (cls) el.className = "rc-" + cls;
    if (label) el.textContent = label;
    parent.append(el);
    return el;
  }

  function draw(parent, tag, attrs = {}, label) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    if (label) el.textContent = label;
    parent.append(el);
    return el;
  }

  async function records(filename) {
    const res = await fetch(base + filename);
    if (!res.ok) throw new Error(filename);
    const [head, ...rows] = (await res.text()).trim().split(/\r?\n/);
    const keys = head.split(",");
    return rows.map(row => {
      const fields = row.split(",");
      if (fields.length !== keys.length) throw new Error(filename);
      return Object.fromEntries(keys.map((key, i) => [key, fields[i]]));
    });
  }

  function frame(root, title, options, render) {
    const head = node(root, "div", "head");
    node(head, "div", "title", title);
    const controls = node(head, "div", "tabs");
    const body = node(root, "div", "body");
    body.setAttribute("aria-live", "polite");
    const activate = selected => {
      for (const button of controls.children)
        button.setAttribute("aria-pressed", button === selected);
      body.replaceChildren();
      render(body, selected.textContent);
    };
    for (const option of options) {
      const button = node(controls, "button", "", option);
      button.type = "button";
      button.onclick = () => activate(button);
    }
    activate(controls.firstChild);
  }

  function plot(body, label, paint) {
    const graph = node(body, "div", "plot");
    const svg = draw(graph, "svg", {role: "img", "aria-label": label});
    const observer = new ResizeObserver(() => {
      if (!graph.isConnected) return observer.disconnect();
      const w = graph.clientWidth;
      if (!w) return;
      svg.replaceChildren();
      svg.setAttribute("viewBox", "0 0 " + w + " 184");
      paint(svg, w);
    });
    observer.observe(graph);
    return graph;
  }

  function grid(svg, w, levels, y, format) {
    for (const level of levels) {
      draw(svg, "line", {x1: 0, x2: w - 46, y1: y(level), y2: y(level),
        stroke: "var(--line)", "stroke-dasharray": level ? "3 3" : "none"});
      draw(svg, "text", {x: w - 1, y: y(level) + 4, "text-anchor": "end"}, format(level));
    }
  }

  async function payments(root) {
    const all = await records("metadao-direct.csv");
    const categories = [
      ["Names MetaLeX", "Named payments", green],
      ["Installment pattern", "Likely installments", blue],
      ["Treasury distribution", "Mixed payments", lilac],
      ["Other service-provider transfer", "Purpose unknown", amber],
    ];
    frame(root, "MetaDAO payments", ["Sep 3 memo", "Dec 17 update"], (body, choice) => {
      const memo = choice === "Sep 3 memo";
      const rows = all.filter(r => (!memo || r.through_memo === "True") && r.classification !== "Counsel pass-through");
      const start = Date.parse("2025-09-19"), end = Date.parse(memo ? "2026-09-03" : "2026-12-17");
      const sum = data => data.reduce((n, r) => n + Number(r.USDC), 0);
      const total = node(body, "div", "stat");
      const number = node(total, "span");
      const label = node(total, "span", "unit");
      const series = node(body, "div");
      const legend = node(body, "div", "key");
      let active;
      function select(button) {
        active = active === button ? null : button;
        for (const item of legend.children) item.setAttribute("aria-pressed", item === active);
        const selected = rows.filter(r => !active || r.classification === active.value);
        const value = sum(selected);
        const ink = active?.style.getPropertyValue("--ink") || green;
        number.textContent = money(value);
        number.style.color = ink;
        label.textContent = "USDC · " + selected.length + (selected.length === 1 ? " transfer" : " transfers");
        series.replaceChildren();
        plot(series, "Cumulative payments to the MetaLeX recipient through " + choice +
          " 2026, excluding outside counsel. " + number.textContent + " USDC.", (svg, w) => {
          const limit = w - 46;
          const x = day => 4 + (Date.parse(day) - start) / (end - start) * (limit - 10);
          const y = v => 154 - v / 250000 * 142;
          grid(svg, w, [0, 62500, 125000, 187500, 250000], y, v => v ? v / 1000 + "k" : "0");
          const ticks = ["2025-09-19", "2026-01-01", "2026-05-01", "2026-09-01"];
          if (!memo) ticks.push("2026-12-01");
          ticks.forEach((d, i) => {
            const last = i === ticks.length - 1;
            if (w < 360 && i && !last && i !== 2) return;
            draw(svg, "text", {x: x(d), y: 177,
              "text-anchor": !i ? "start" : last ? "end" : "middle"},
              last ? (memo ? "Sep ’26" : "Dec ’26") : ["Sep ’25", "Jan ’26", "May", "Sep"][i]);
          });
          const gradient = draw(draw(svg, "defs"), "linearGradient", {id: "rc-fill", x2: 0, y2: 1});
          draw(gradient, "stop", {offset: 0, "stop-color": ink, "stop-opacity": .32});
          draw(gradient, "stop", {offset: 1, "stop-color": ink, "stop-opacity": .02});
          let balance = 0, path = "M4 154";
          for (const row of selected) {
            balance += Number(row.USDC);
            path += " H" + x(row.date_utc) + " V" + y(balance);
          }
          path += " H" + (limit - 6);
          draw(svg, "path", {d: path + " V154 Z", fill: "url(#rc-fill)"});
          draw(svg, "path", {d: path, stroke: ink, "stroke-width": 2.4, fill: "none"});
          draw(svg, "circle", {cx: limit - 6, cy: y(balance), r: 4.5, fill: ink, stroke: "var(--panel)", "stroke-width": 2});
        });
      }
      for (const [category, name, ink] of categories) {
        const item = node(legend, "button");
        item.type = "button";
        item.value = category;
        item.style.setProperty("--ink", ink);
        node(item, "span", "swatch", name);
        node(item, "span", "amount", money(sum(rows.filter(r => r.classification === category))));
        item.onclick = () => select(item);
      }
      select(null);
      node(body, "div", "note", "Cumulative USDC since September 2025. Excludes 27,000 for counsel and all project tokens.");
    });
  }

  function royalties(root) {
    const quarters = [[886451, 44867], [313772, 16796], [634851, 28760]];
    frame(root, "MetaDAO royalties in 2026", ["Expense", "% of revenue"], (body, choice) => {
      quarters.forEach(([revenue, expense], i) => {
        const rate = 100 * expense / revenue;
        const line = node(body, "div", "quarter");
        node(line, "span", "", "Q" + (i + 1));
        const track = node(line, "div", "track");
        node(track, "div", "fill").style.width = (choice === "Expense" ? 100 * expense / 50000 : 100 * rate / 6) + "%";
        node(line, "span", "amount", choice === "Expense" ? dollars(expense) : money(rate) + "%");
      });
      node(body, "div", "note", "Reported royalty costs across all recipients. MetaDAO does not identify individual payees.");
    });
  }

  async function treasury(root) {
    const rows = await records("monthly-stablecoins.csv");
    frame(root, "Stablecoin flows", ["2026", "2025", "2024"], (body, year) => {
      const months = rows.filter(r => r.month_UTC.startsWith(year));
      const names = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
      const top = year === "2024" ? 2200000 : 800000;
      const detail = node(body, "div", "flow");
      const graph = plot(body, year + " monthly wallet inflows and outflows in dollars", (svg, w) => {
        const y = v => 116 - v / top * 104;
        const lower = year === "2024" ? -550000 : -200000;
        grid(svg, w, [lower, 0, top / 2, top], y,
          v => !v ? "0" : Math.abs(v) >= 1000000 ? v / 1000000 + "M" : v / 1000 + "k");
        const step = (w - 46) / 12;
        months.forEach((r, i) => {
          const x = step * (i + .5);
          for (const value of [Number(r.in_total), -Number(r.out_total)]) {
            if (!value) continue;
            draw(svg, "rect", {x: x - .31 * step, width: .62 * step, y: y(Math.max(0, value)),
              height: Math.abs(y(value) - y(0)), rx: 1, fill: value > 0 ? green : amber});
          }
          draw(svg, "text", {x, y: 176, "text-anchor": "middle"}, w < 360 ? names[i][0] : names[i]);
        });
      });
      const controls = node(graph, "div", "months");
      months.forEach((r, i) => {
        const item = node(controls, "button");
        item.type = "button";
        const period = names[i] + " " + year;
        const incoming = "In $" + money(Number(r.in_total)), outgoing = "Out $" + money(Number(r.out_total));
        item.setAttribute("aria-label", [period, incoming, outgoing].join(", "));
        const show = () => {
          if (item.getAttribute("aria-pressed") === "true") return;
          for (const button of controls.children) button.setAttribute("aria-pressed", button === item);
          detail.replaceChildren();
          node(detail, "span", "amount", period);
          node(detail, "span", "in", incoming);
          node(detail, "span", "out", outgoing);
        };
        item.onfocus = item.onclick = item.onpointerenter = show;
      });
      controls.lastChild.click();
      node(body, "div", "note", "Ethereum, Arbitrum and Base. Includes swaps and transfers to exchanges." +
        (year === "2026" ? " December through the 17th." : year === "2024" ? " January from the 25th." : ""));
    });
  }

  for (const root of document.querySelectorAll("[data-research-chart]")) {
    const type = root.dataset.researchChart;
    root.classList.add("rc-chart");
    Promise.resolve().then(() => ({ payments, royalties, treasury })[type](root)).catch(() => {
      root.replaceChildren();
      const retry = node(root, "button", "retry", "Reload chart");
      retry.type = "button";
      retry.onclick = () => location.reload();
    });
  }
})();
