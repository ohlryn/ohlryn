// Trades and daily equity from examples/guide-walkthrough/expected.
// Each endpoint indexes a day on the account equity curve, starting January 1.
const trades = [
  {
    symbol: "DEMO",
    opened: "02.10",
    closed: "03.04",
    net: -11.91,
    firstDay: 40,
    lastDay: 62,
  },
  {
    symbol: "DEMOPERP",
    opened: "02.14",
    closed: "04.02",
    net: 433.78,
    firstDay: 44,
    lastDay: 91,
  },
  {
    symbol: "DEMO",
    opened: "03.05",
    closed: "05.20",
    net: 1058.86,
    firstDay: 63,
    lastDay: 139,
  },
  {
    symbol: "DEMOPERP",
    opened: "04.20",
    closed: "06.29",
    net: 913.77,
    firstDay: 109,
    lastDay: 179,
  },
  {
    symbol: "DEMO",
    opened: "06.02",
    closed: "06.29",
    net: 372.99,
    firstDay: 152,
    lastDay: 179,
  },
];

function mountChart(chart) {
  const svg = chart.querySelector("svg");
  const curve = svg.querySelector("polyline");
  const previous = chart.querySelector("#prev");
  const next = chart.querySelector("#next");
  const counter = chart.querySelector("#counter");
  const receipt = chart.querySelector("#receipt");
  const dates = receipt.querySelector("span");
  const profit = receipt.querySelector("b");
  const korean = document.documentElement.lang === "ko";
  let current = 0;

  const band = document.createElementNS(svg.namespaceURI, "rect");
  band.setAttribute("y", 22);
  band.setAttribute("height", 159);
  band.setAttribute("fill", "#88ebd2");
  band.setAttribute("opacity", ".14");
  curve.before(band);

  const dots = [0, 1].map(() => {
    const dot = document.createElementNS(svg.namespaceURI, "circle");
    dot.setAttribute("r", 4.5);
    dot.setAttribute("fill", "#fff");
    svg.append(dot);
    return dot;
  });

  function selectTrade(offset) {
    current = (current + offset + trades.length) % trades.length;
    const { symbol, opened, closed, net, firstDay, lastDay } = trades[current];
    const start = curve.points[firstDay];
    const end = curve.points[lastDay];

    band.setAttribute("x", start.x);
    band.setAttribute("width", end.x - start.x);
    [start, end].forEach(({ x, y }, index) => {
      dots[index].setAttribute("cx", x);
      dots[index].setAttribute("cy", y);
    });

    counter.textContent = `${korean ? "거래" : "Trade"} ${current + 1} / ${trades.length}`;
    dates.textContent = `${symbol}   ${opened} – ${closed}`;
    profit.className = net < 0 ? "neg" : "pos";
    const sign = net < 0 ? "−" : "+";
    profit.textContent = `${korean ? "순손익" : "Net"} ${sign}${Math.abs(net).toFixed(2)} USDT`;
  }

  previous.addEventListener("click", () => selectTrade(-1));
  next.addEventListener("click", () => selectTrade(1));
  selectTrade(0);
  previous.hidden = false;
  next.hidden = false;
}

const chart = document.querySelector("[data-trade-chart]");
if (chart) mountChart(chart);
