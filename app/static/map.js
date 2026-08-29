/*
 * Минимальная карта на тайлах OpenStreetMap.
 *
 * Своя реализация вместо Leaflet по той же причине, по которой в проекте нет
 * сборки: никаких зависимостей и CDN. Нужно ровно три вещи — тайлы, перетаскивание
 * и маркеры, это ~150 строк.
 */

class MiniMap {
  constructor(container, options = {}) {
    this.el = container;
    this.el.classList.add('minimap');
    this.center = options.center || { lat: 59.9386, lon: 30.3141 }; // Петербург
    this.zoom = options.zoom || 11;
    this.minZoom = 9;
    this.maxZoom = 18;
    this.markers = [];
    this.selectHandler = null;
    this.tiles = new Map();
    this.pinNodes = new Map();

    this.layer = document.createElement('div');
    this.layer.className = 'minimap-layer';

    this.pins = document.createElement('div');
    this.pins.className = 'minimap-pins';

    const controls = document.createElement('div');
    controls.className = 'minimap-controls';
    controls.append(
      this.button('+', () => this.zoomBy(1)),
      this.button('−', () => this.zoomBy(-1)),
      this.button('⤢', () => this.fit(), 'Показать все точки'),
    );

    const credit = document.createElement('a');
    credit.className = 'minimap-credit';
    credit.href = 'https://www.openstreetmap.org/copyright';
    credit.target = '_blank';
    credit.rel = 'noreferrer';
    credit.textContent = '© OpenStreetMap';

    this.el.append(this.layer, this.pins, controls, credit);
    this.bind();
    requestAnimationFrame(() => this.render());
  }

  button(text, onClick, title) {
    const node = document.createElement('button');
    node.type = 'button';
    node.textContent = text;
    if (title) node.title = title;
    node.onclick = (event) => { event.stopPropagation(); onClick(); };
    return node;
  }

  /* ---------- проекция ---------- */

  get worldSize() { return 256 * Math.pow(2, this.zoom); }

  project(lat, lon) {
    const sin = Math.sin((lat * Math.PI) / 180);
    return {
      x: ((lon + 180) / 360) * this.worldSize,
      y: (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * this.worldSize,
    };
  }

  unproject(x, y) {
    const lon = (x / this.worldSize) * 360 - 180;
    const n = Math.PI - (2 * Math.PI * y) / this.worldSize;
    const lat = (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    return { lat, lon };
  }

  get size() {
    return { width: this.el.clientWidth, height: this.el.clientHeight };
  }

  get origin() {
    const center = this.project(this.center.lat, this.center.lon);
    const { width, height } = this.size;
    return { x: center.x - width / 2, y: center.y - height / 2 };
  }

  /* ---------- взаимодействие ---------- */

  bind() {
    let dragging = null;

    this.el.addEventListener('pointerdown', (event) => {
      if (event.target.closest('.minimap-controls, .minimap-credit, .minimap-pin')) return;
      dragging = { x: event.clientX, y: event.clientY };
      this.el.setPointerCapture(event.pointerId);
      this.el.classList.add('dragging');
    });

    this.el.addEventListener('pointermove', (event) => {
      if (!dragging) return;
      const dx = event.clientX - dragging.x;
      const dy = event.clientY - dragging.y;
      dragging = { x: event.clientX, y: event.clientY };

      const center = this.project(this.center.lat, this.center.lon);
      this.center = this.unproject(center.x - dx, center.y - dy);
      this.render();
    });

    const stop = (event) => {
      if (!dragging) return;
      dragging = null;
      this.el.classList.remove('dragging');
      try { this.el.releasePointerCapture(event.pointerId); } catch { /* уже отпущен */ }
    };
    this.el.addEventListener('pointerup', stop);
    this.el.addEventListener('pointercancel', stop);

    this.el.addEventListener('wheel', (event) => {
      event.preventDefault();
      const rect = this.el.getBoundingClientRect();
      const point = { x: event.clientX - rect.left, y: event.clientY - rect.top };
      this.zoomBy(event.deltaY < 0 ? 1 : -1, point);
    }, { passive: false });

    this.resizeObserver = new ResizeObserver(() => this.render());
    this.resizeObserver.observe(this.el);
  }

  zoomBy(delta, anchor) {
    const target = Math.max(this.minZoom, Math.min(this.maxZoom, this.zoom + delta));
    if (target === this.zoom) return;

    if (anchor) {
      // Точка под курсором должна остаться на месте.
      const origin = this.origin;
      const world = { x: origin.x + anchor.x, y: origin.y + anchor.y };
      const geo = this.unproject(world.x, world.y);
      this.zoom = target;
      const after = this.project(geo.lat, geo.lon);
      const { width, height } = this.size;
      this.center = this.unproject(
        after.x - (anchor.x - width / 2),
        after.y - (anchor.y - height / 2),
      );
    } else {
      this.zoom = target;
    }
    this.render();
  }

  setView(lat, lon, zoom) {
    this.center = { lat, lon };
    if (zoom) this.zoom = Math.max(this.minZoom, Math.min(this.maxZoom, zoom));
    this.render();
  }

  fit() {
    const points = this.markers.filter((m) => Number.isFinite(m.lat) && Number.isFinite(m.lon));
    if (!points.length) return;
    if (points.length === 1) return this.setView(points[0].lat, points[0].lon, 14);

    const lats = points.map((p) => p.lat);
    const lons = points.map((p) => p.lon);
    const bounds = {
      north: Math.max(...lats), south: Math.min(...lats),
      east: Math.max(...lons), west: Math.min(...lons),
    };
    this.center = { lat: (bounds.north + bounds.south) / 2, lon: (bounds.east + bounds.west) / 2 };

    const { width, height } = this.size;
    for (let zoom = this.maxZoom; zoom >= this.minZoom; zoom -= 1) {
      this.zoom = zoom;
      const a = this.project(bounds.north, bounds.west);
      const b = this.project(bounds.south, bounds.east);
      if (Math.abs(b.x - a.x) < width * 0.85 && Math.abs(b.y - a.y) < height * 0.85) break;
    }
    this.render();
  }

  onSelect(handler) { this.selectHandler = handler; }

  setMarkers(markers) {
    this.markers = markers;

    // Узлы переиспользуем: пересоздавать их на каждый сдвиг мыши расточительно.
    const alive = new Set(markers.map((marker) => marker.id));
    for (const [id, node] of this.pinNodes) {
      if (!alive.has(id)) { node.remove(); this.pinNodes.delete(id); }
    }
    markers.forEach((marker) => {
      if (!this.pinNodes.has(marker.id)) this.pinNodes.set(marker.id, this.createPin(marker));
    });
    this.renderPins();
  }

  setActive(id) {
    this.activeId = id;
    this.renderPins();
  }

  createPin(marker) {
    const pin = document.createElement('button');
    pin.type = 'button';
    pin.className = 'minimap-pin';
    pin.title = marker.title || '';

    // Форма-«капля» повёрнута на 45°, подпись внутри — обратно, чтобы не косила.
    const shape = document.createElement('span');
    shape.className = 'minimap-pin-shape';
    const label = document.createElement('span');
    label.className = 'minimap-pin-label';
    label.textContent = marker.label || '';
    shape.appendChild(label);
    pin.appendChild(shape);

    pin.onclick = (event) => {
      event.stopPropagation();
      this.setActive(marker.id);
      if (this.selectHandler) this.selectHandler(marker);
    };
    this.pins.appendChild(pin);
    return pin;
  }

  /* ---------- отрисовка ---------- */

  render() {
    this.renderTiles();
    this.renderPins();
  }

  renderTiles() {
    const { width, height } = this.size;
    if (!width || !height) return;

    const origin = this.origin;
    const zoom = this.zoom;
    const count = Math.pow(2, zoom);
    const minX = Math.floor(origin.x / 256);
    const maxX = Math.floor((origin.x + width) / 256);
    const minY = Math.max(0, Math.floor(origin.y / 256));
    const maxY = Math.min(count - 1, Math.floor((origin.y + height) / 256));

    const alive = new Set();
    for (let x = minX; x <= maxX; x += 1) {
      for (let y = minY; y <= maxY; y += 1) {
        const wrapped = ((x % count) + count) % count;
        const key = `${zoom}/${wrapped}/${y}`;
        alive.add(key);

        let tile = this.tiles.get(key);
        if (!tile) {
          tile = document.createElement('img');
          tile.className = 'minimap-tile';
          tile.loading = 'lazy';
          tile.alt = '';
          tile.src = `https://tile.openstreetmap.org/${zoom}/${wrapped}/${y}.png`;
          this.tiles.set(key, tile);
          this.layer.appendChild(tile);
        }
        tile.style.transform = `translate(${x * 256 - origin.x}px, ${y * 256 - origin.y}px)`;
      }
    }

    for (const [key, tile] of this.tiles) {
      if (!alive.has(key)) { tile.remove(); this.tiles.delete(key); }
    }
  }

  renderPins() {
    const origin = this.origin;
    this.markers.forEach((marker) => {
      const node = this.pinNodes.get(marker.id);
      if (!node) return;
      if (!Number.isFinite(marker.lat) || !Number.isFinite(marker.lon)) {
        node.style.display = 'none';
        return;
      }
      const point = this.project(marker.lat, marker.lon);
      // Позиционируем через left/top, а не transform: transform на самом пине
      // складывался бы с поворотом «капли» и уводил метку в сторону.
      node.style.display = '';
      node.style.left = `${point.x - origin.x}px`;
      node.style.top = `${point.y - origin.y}px`;
      node.classList.toggle('active', marker.id === this.activeId);
    });
  }

}
