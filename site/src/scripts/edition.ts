const motion = matchMedia("(prefers-reduced-motion: reduce)");
const hero = document.querySelector<HTMLElement>(".hero-art")!;
const photos = document.querySelector<HTMLElement>(".photos")!;
const film = document.querySelector<HTMLVideoElement>(".film video")!;
const allowVideo = !(
  navigator as Navigator & { connection?: { saveData?: boolean } }
).connection?.saveData;
const active = new Set<Element>();
let frame = 0;
let filmURL = "";
let loadingFilm = false;
let lastSeek = -1;

function paint() {
  frame = 0;
  if (motion.matches || document.hidden) return;
  if (active.has(hero))
    hero.style.setProperty(
      "--drift",
      Math.min(12, window.scrollY * 0.035) + "px",
    );
  if (active.has(photos)) {
    const offset =
      (innerHeight / 2 - photos.getBoundingClientRect().top) / innerHeight;
    photos.style.setProperty(
      "--lift",
      Math.max(-10, Math.min(10, offset * 14)) + "px",
    );
  }
  if (active.has(film) && Number.isFinite(film.duration) && !film.seeking) {
    const rect = film.getBoundingClientRect();
    const fraction = Math.min(
      1,
      Math.max(0, (innerHeight - rect.top) / (innerHeight + rect.height)),
    );
    const time = fraction * (film.duration - 0.06);
    if (Math.abs(time - lastSeek) > 0.045) {
      lastSeek = time;
      film.currentTime = time;
    }
  }
}
function queue() {
  if (!frame && active.size && !motion.matches)
    frame = requestAnimationFrame(paint);
}
async function syncFilm() {
  if (motion.matches || !allowVideo) {
    film.classList.remove("has-frame");
    if (film.hasAttribute("src")) {
      film.removeAttribute("src");
      film.load();
      URL.revokeObjectURL(filmURL);
      filmURL = "";
      lastSeek = -1;
    }
  } else if (active.has(film) && !filmURL && !loadingFilm) {
    loadingFilm = true;
    try {
      // A local blob stays seekable on static hosts without HTTP range support.
      const response = await fetch(film.dataset.src!);
      if (!response.ok) return;
      const clip = await response.blob();
      if (motion.matches) return;
      filmURL = URL.createObjectURL(clip);
      film.preload = "auto";
      film.src = filmURL;
    } catch {
      // Keep the ink poster if the film cannot be loaded.
    } finally {
      loadingFilm = false;
    }
  }
}
const observer = new IntersectionObserver((entries) => {
  for (const { target, isIntersecting } of entries) {
    if (isIntersecting) active.add(target);
    else active.delete(target);
  }
  syncFilm();
  queue();
});
[hero, photos, film].forEach((el) => observer.observe(el));
film.addEventListener("loadeddata", queue);
film.addEventListener("seeked", () => {
  if (film.readyState >= 2) film.classList.add("has-frame");
  queue();
});
window.addEventListener("scroll", queue, { passive: true });
document.addEventListener("visibilitychange", queue);
motion.addEventListener("change", () => {
  syncFilm();
  queue();
});

const reveal = new IntersectionObserver((entries) => {
  for (const entry of entries)
    if (entry.isIntersecting) {
      entry.target.classList.add("in-view");
      reveal.unobserve(entry.target);
    }
});
document.querySelectorAll("main section").forEach((el) => reveal.observe(el));
