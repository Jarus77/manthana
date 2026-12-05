import {
  AmbientLight,
  BufferGeometry,
  Color,
  DirectionalLight,
  DoubleSide,
  Float32BufferAttribute,
  Group,
  Mesh,
  MeshStandardMaterial,
  PerspectiveCamera,
  Scene,
  WebGLRenderer,
} from "three";

// Sweep a strip of paper around an open helix, rolling its face along the curve.
function strip(phase: number, color: number) {
  const vertices: number[] = [],
    indices: number[] = [];
  const slices = 120;
  for (let i = 0; i <= slices; i++) {
    const t = i / slices,
      a = phase + t * Math.PI * 1.75;
    const roll = a * 1.45 - phase;
    for (const side of [-1, 1]) {
      const width = side * (0.21 + 0.055 * Math.sin(t * Math.PI));
      const radius = 1.35 + width * Math.cos(roll);
      vertices.push(
        radius * Math.cos(a),
        0.68 * Math.sin(a * 1.8 - phase) + width * Math.sin(roll),
        radius * Math.sin(a),
      );
    }
    if (i) {
      const j = i * 2;
      indices.push(j - 2, j - 1, j, j, j - 1, j + 1);
    }
  }
  const geometry = new BufferGeometry();
  geometry.setAttribute("position", new Float32BufferAttribute(vertices, 3));
  geometry.setIndex(indices);
  geometry.computeVertexNormals();
  return new Mesh(
    geometry,
    new MeshStandardMaterial({ color, side: DoubleSide, roughness: 0.92 }),
  );
}

export function mountRibbons(
  host: HTMLElement,
  canvas: HTMLCanvasElement,
  context: WebGL2RenderingContext,
  motion: MediaQueryList,
) {
  const renderer = new WebGLRenderer({
    canvas,
    context,
    alpha: true,
    antialias: true,
  });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
  renderer.setClearColor(new Color(0xffffff), 0);
  const scene = new Scene(),
    group = new Group();
  group.add(strip(0, 0x373887), strip(Math.PI, 0x696aa7));
  scene.add(group);
  scene.add(new AmbientLight(0xffffff, 1.65));
  const light = new DirectionalLight(0xfff3dc, 2.6);
  light.position.set(-3, 5, 4);
  scene.add(light);
  const camera = new PerspectiveCamera(32, 1, 0.1, 40);
  camera.position.set(0, 1.7, 5.1);
  camera.lookAt(0, 0, 0);
  canvas.setAttribute("aria-hidden", "true");
  host.append(canvas);

  let frame = 0;
  let visible = false;
  let pointer = 0;
  let settledAt = 0;

  function requestDraw() {
    if (!frame && visible && !document.hidden && !motion.matches) {
      frame = requestAnimationFrame(draw);
    }
  }
  function draw(now: number) {
    frame = 0;
    const rect = host.getBoundingClientRect();
    const scroll = (innerHeight / 2 - rect.top - rect.height / 2) / innerHeight;
    const entry = Math.max(0, (settledAt - now) / 1500);
    const angle =
      scroll * 0.8 +
      Number(host.dataset.pose ?? 2) * 0.19 +
      pointer * 0.47 -
      entry * entry * 0.6;
    const tilt = -0.24 + pointer * 0.21;
    group.rotation.y += (angle - group.rotation.y) * 0.16;
    group.rotation.z += (tilt - group.rotation.z) * 0.16;
    renderer.render(scene, camera);
    if (
      entry > 0 ||
      Math.abs(angle - group.rotation.y) + Math.abs(tilt - group.rotation.z) >
        0.001
    )
      requestDraw();
  }
  function sync() {
    cancelAnimationFrame(frame);
    frame = 0;
    canvas.hidden = motion.matches;
    requestDraw();
  }
  const size = new ResizeObserver(() => {
    renderer.setSize(host.clientWidth, host.clientHeight, false);
    camera.aspect = host.clientWidth / host.clientHeight;
    camera.updateProjectionMatrix();
    requestDraw();
  });
  size.observe(host);
  const intersection = new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting;
    if (visible) settledAt = performance.now() + 1500;
    sync();
  });
  intersection.observe(host);
  const pose = new MutationObserver(requestDraw);
  pose.observe(host, { attributes: true, attributeFilter: ["data-pose"] });
  const listeners = new AbortController();
  const options = { signal: listeners.signal };
  host.addEventListener(
    "pointermove",
    (e) => {
      pointer =
        (2 * (e.clientX - host.getBoundingClientRect().left)) /
          host.clientWidth -
        1;
      requestDraw();
    },
    options,
  );
  host.addEventListener(
    "pointerleave",
    () => {
      pointer = 0;
      requestDraw();
    },
    options,
  );
  window.addEventListener("scroll", requestDraw, { ...options, passive: true });
  document.addEventListener("visibilitychange", sync, options);
  motion.addEventListener("change", sync, options);
  canvas.addEventListener(
    "webglcontextlost",
    () => {
      visible = false;
      sync();
      listeners.abort();
      pose.disconnect();
      intersection.disconnect();
      size.disconnect();
      renderer.dispose();
      canvas.remove();
    },
    { once: true },
  );
}
