(async () => {
  const content = document.getElementById("guide-content");
  try {
    const response = await fetch("/docs/user-guide.md");
    if (!response.ok) throw new Error("The guide could not be loaded.");
    content.innerHTML = Markdown.render(await response.text());
  } catch {
    content.textContent = "The guide could not be loaded. Please try again.";
  }
})();
