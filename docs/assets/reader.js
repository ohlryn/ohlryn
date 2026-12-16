const korean = document.documentElement.lang === "ko";

function fold(first, title) {
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  details.className = "opt";
  summary.append(title);
  details.append(summary);
  first.before(details);
  return details;
}

function prepareArticle(reader) {
  const article = reader.closest("article");
  const intro = article.querySelector("#reader-intro");
  if (intro) article.querySelector("h1").after(intro.content.cloneNode(true));

  const headings = Array.from(article.querySelectorAll(":scope > h2"));
  const openSections = reader.dataset.openSections;
  // Guides choose what to fold so prerequisites and warnings stay with commands.
  if (
    openSections !== "" ||
    (!reader.hasAttribute("data-guide") &&
      (headings.length > 7 || article.textContent.length > 5300))
  ) {
    for (const heading of headings.slice(Number(openSections))) {
      const content = [];
      for (
        let next = heading.nextElementSibling;
        next && next.tagName !== "H2";
        next = next.nextElementSibling
      ) {
        content.push(next);
      }
      if (!content.length) continue;

      const details = document.createElement("details");
      const summary = document.createElement("summary");
      details.className = "opt";
      heading.before(details);
      summary.append(heading);
      details.append(summary, ...content);
    }
  }

  for (const pre of article.querySelectorAll("pre")) {
    const box = pre.closest(".highlight") || pre;
    if (
      pre.closest("details") ||
      pre.textContent.trimEnd().split("\n").length <= 13
    )
      continue;
    if (box.matches(".language-bash, .language-shell, .language-sh")) continue;
    fold(box, korean ? "전체 예시 보기" : "View full example").append(box);
  }
}

function revealFragment() {
  const id = location.hash.slice(1);
  if (!id) return;
  let target;
  try {
    target = document.getElementById(decodeURIComponent(id));
  } catch {
    return; // A malformed fragment is not a document anchor.
  }
  let opened = false;
  for (let node = target; node; node = node.parentElement) {
    if (node instanceof HTMLDetailsElement && !node.open) {
      node.open = true;
      opened = true;
    }
  }
  if (opened) target.scrollIntoView();
}

const reader = document.querySelector("[data-reader]");
if (reader) prepareArticle(reader);
window.addEventListener("hashchange", revealFragment);
revealFragment();
