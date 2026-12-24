/* 原生 SVG 知识图谱画布与双向溯源面板（移植并通用化自 stem-graph/app/kg.js） */
(function () {
  const REL_META = {
    PREREQ: { label: '前置', color: '#1b6b54', dash: '' },
    DEPENDS: { label: '依赖', color: '#2563eb', dash: '' },
    APPLIES: { label: '应用', color: '#0d9488', dash: '5 3' },
    CONTRASTS: { label: '对比', color: '#b45309', dash: '3 3' },
    SUPERSEDES: { label: '演进', color: '#be123c', dash: '6 3' },
    CONTAINS: { label: '归属', color: '#64748b', dash: '2 2' },
    RELATED: { label: '强关联', color: '#db2777', dash: '', arrow: false }, // 文档间强关联：入库时由检索内核自动派生，语义对称
    MENTIONS: { label: '涉及', color: '#0e7490', dash: '1 4' },            // 桥接概念 → 文档：被 >=2 篇共享的概念才成节点
    CUSTOM: { label: '自定义', color: '#7c3aed', dash: '5 2' },
  };

  // 强关联在库中以对称双行存储：画布上每对只画一条
  const drawEdges = (edges) => {
    const seen = new Set();
    return edges.filter((e) => {
      if (e.rel !== 'RELATED') return true;
      const key = e.src < e.dst ? `${e.src}|${e.dst}` : `${e.dst}|${e.src}`;
      return seen.has(key) ? false : (seen.add(key), true);
    });
  };

  // 中心节点的邻接按关系类型分组：强关联（对称）与概念不分子父方向，仅有向的自定义边才分上下游
  const DIRECTED_RELS = ['PREREQ', 'DEPENDS', 'APPLIES', 'CONTRASTS', 'SUPERSEDES', 'CUSTOM'];
  const incidentOf = (trace, centerId) => {
    const nmap = new Map([...(trace.upstream || []), ...(trace.downstream || []), ...(trace.center ? [trace.center] : [])].map((n) => [n.id, n]));
    const pick = (rels, dir) => {
      const seen = new Set();
      return (trace.edges || [])
        .filter((e) => rels.includes(e.rel) && (dir === 'out' ? e.src === centerId : dir === 'in' ? e.dst === centerId : e.src === centerId || e.dst === centerId))
        .sort((a, b) => b.weight - a.weight)
        .map((e) => ({ n: nmap.get(e.src === centerId ? e.dst : e.src), e })) // 节点 + 触达它的那条边（阅读页要显示边的备注）
        .filter((x) => x.n && !seen.has(x.n.id) && seen.add(x.n.id));
    };
    return {
      domains: pick(['CONTAINS'], 'in'), concepts: pick(['MENTIONS'], 'in'), related: pick(['RELATED']),
      up: pick(DIRECTED_RELS, 'in'), down: pick(DIRECTED_RELS, 'out'),
    };
  };

  const esc = (s) =>
    String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');

  // 节点标题按字宽截断（全角约 12.5px、半角约 7.2px，与 12.5px 粗体字号匹配），超出补省略号；完整名称在悬停提示里
  const fitLabel = (label, width) => {
    let used = 0;
    let out = '';
    for (const ch of String(label || '')) {
      const w = ch.charCodeAt(0) > 0x2e7f ? 12.5 : 7.2;
      if (used + w > width) return out + '…';
      out += ch;
      used += w;
    }
    return out;
  };

  const edgePath = (p1, p2, idxOffset) => {
    const dx = p2.x - p1.x;
    const sx = dx >= 0 ? p1.x + p1.w / 2 : p1.x - p1.w / 2;
    const sy = p1.y;
    const ex = dx >= 0 ? p2.x - p2.w / 2 : p2.x + p2.w / 2;
    const ey = p2.y;
    const mx = (sx + ex) / 2;
    const curve = Math.abs(dx) < 60 ? (dx >= 0 ? 70 : -70) : 0;
    const bend = idxOffset ? (idxOffset % 2 === 0 ? 18 : -18) : 0;
    const cx1 = sx + (ex - sx) * 0.42 + curve;
    const cy1 = sy + bend;
    const cx2 = ex - (ex - sx) * 0.42 + curve;
    const cy2 = ey + bend;
    return {
      d: `M${sx},${sy} C${cx1},${cy1} ${cx2},${cy2} ${ex},${ey}`,
      lx: mx + curve * 0.55,
      ly: (sy + ey) / 2 + bend * 0.65,
    };
  };

  // 泳道只在实际有这类节点时出现：没有真实领域（或没有桥接概念）就不留空列
  const LANES = [['domain', '领域骨架'], ['concept', '核心概念'], ['doc', '知识库文档']];
  const DEFAULT_STRAND = '未分类';
  const laneOf = (n) => (n.kind === 'domain' || n.kind === 'concept' ? n.kind : 'doc');

  // avail：画布可用宽度。列距与节点宽度随它收缩，保证最右一列不被容器裁切
  function buildGlobalLayout(g, avail = 1100) {
    const strands = Array.from(new Set(g.nodes.map((n) => n.strand || DEFAULT_STRAND)));
    if (!strands.length) strands.push(DEFAULT_STRAND);
    const lanes = LANES.filter(([kind]) => g.nodes.some((n) => laneOf(n) === kind));
    const laneIdx = Object.fromEntries(lanes.map(([kind], i) => [kind, i]));
    const buckets = {};
    const rowOf = {};
    g.nodes.forEach((n) => {
      const r = strands.indexOf(n.strand || DEFAULT_STRAND);
      const c = laneIdx[laneOf(n)];
      rowOf[n.id] = r;
      const k = `${r}|${c}`;
      (buckets[k] = buckets[k] || []).push(n);
    });

    const rowHeights = strands.map((_, r) => {
      let maxInCell = 1;
      for (let c = 0; c < lanes.length; c++) maxInCell = Math.max(maxInCell, (buckets[`${r}|${c}`] || []).length);
      return Math.max(110, maxInCell * 68 + 36);
    });
    const rowTop = [];
    let acc = 46;
    rowHeights.forEach((h) => {
      rowTop.push(acc);
      acc += h;
    });

    const padX = 24;
    const colW = Math.max(196, Math.min(lanes.length >= 3 ? 290 : 330, (avail - padX * 2) / Math.max(1, lanes.length)));
    const nodeW = Math.min(204, colW - 48);
    const colX = (c) => padX + c * colW + colW / 2;
    const pos = {};
    Object.entries(buckets).forEach(([k, arr]) => {
      const [r, c] = k.split('|').map(Number);
      const cellH = rowHeights[r];
      const step = arr.length > 1 ? Math.min(64, (cellH - 36) / arr.length) : 0;
      const startY = rowTop[r] + (cellH - (arr.length - 1) * step) / 2;
      arr.forEach((n, idx) => {
        pos[n.id] = { x: colX(c), y: startY + idx * step, w: nodeW, h: 46 };
      });
    });

    // 概念节点对齐到其关联文档的垂直中心（连线更短、一眼看出它在串哪些文档），同泳道内再相互避让
    const linkedY = {};
    g.edges.forEach((e) => {
      if (e.rel === 'MENTIONS' && pos[e.src] && pos[e.dst]) (linkedY[e.src] = linkedY[e.src] || []).push(pos[e.dst].y);
    });
    const span = (r) => [rowTop[r] + 30, rowTop[r] + rowHeights[r] - 30];
    Object.entries(linkedY).forEach(([id, ys]) => {
      const [lo, hi] = span(rowOf[id]);
      pos[id].y = Math.max(lo, Math.min(hi, ys.reduce((a, b) => a + b, 0) / ys.length));
    });
    const byRow = {};
    Object.keys(linkedY).forEach((id) => (byRow[rowOf[id]] = byRow[rowOf[id]] || []).push(id));
    Object.values(byRow).forEach((ids) => {
      const [lo, hi] = span(rowOf[ids[0]]);
      ids.sort((a, b) => pos[a].y - pos[b].y);
      let floor = lo;
      ids.forEach((id) => { pos[id].y = Math.max(pos[id].y, floor); floor = pos[id].y + 54; });
      let ceil = hi;
      [...ids].reverse().forEach((id) => { pos[id].y = Math.min(pos[id].y, ceil); ceil = pos[id].y - 54; });
    });

    return {
      width: Math.max(avail, padX * 2 + lanes.length * colW),
      height: acc + 28,
      nodes: g.nodes,
      edges: drawEdges(g.edges.filter((e) => pos[e.src] && pos[e.dst])),
      pos,
      strands,
      rowTop,
      rowHeights,
      colTitles: lanes.map((l) => l[1]),
      colX,
    };
  }

  function buildFocusLayout(g, trace, avail = 1100) {
    const nmap = Object.fromEntries(g.nodes.map((n) => [n.id, n]));
    const center = trace.center;
    if (!center) return buildGlobalLayout(g, avail);
    const inc = incidentOf(trace, center.id);
    const colNodes = [[...inc.up, ...inc.concepts].map((x) => x.n).slice(0, 12), [center], [...inc.related, ...inc.down].map((x) => x.n).slice(0, 12)];
    const maxN = Math.max(4, colNodes[0].length, colNodes[2].length);
    const height = Math.max(420, maxN * 66 + 80);
    const padX = 24;
    const colW = Math.max(230, Math.min(310, (avail - padX * 2) / 3));
    const xs = [0, 1, 2].map((c) => padX + c * colW + colW / 2);
    const sideW = Math.min(188, colW - 42);
    const pos = {};
    colNodes.forEach((arr, ci) => {
      const step = arr.length > 1 ? Math.min(68, (height - 80) / arr.length) : 0;
      const sy = height / 2 - ((arr.length - 1) * step) / 2;
      arr.forEach((n, idx) => {
        pos[n.id] = { x: xs[ci], y: sy + idx * step, w: n.id === center.id ? Math.min(216, colW - 14) : sideW, h: 48 };
      });
    });
    const keep = new Set(Object.keys(pos));
    return {
      width: padX * 2 + 3 * colW,
      height,
      nodes: [...keep].map((id) => nmap[id]).filter(Boolean),
      edges: drawEdges((trace.edges || []).filter((e) => keep.has(e.src) && keep.has(e.dst))),
      pos,
      focus: true,
      xs,
    };
  }

  window.LumaKG = {
    REL_META,
    incidentOf, // 阅读页右栏与图谱溯源面板共用同一套分组规则
    async render(host, opts) {
      const { api, namespace, allNamespaces, focusNodeId, onOpenDoc } = opts;
      const state = {
        mode: focusNodeId ? 'focus' : 'global',
        selectedId: focusNodeId || '',
        kw: '',
        relFilter: 'all',
      };

      const gRes = await api(`/api/v1/kg/graph?namespace=${encodeURIComponent(namespace)}&all_namespaces=${allNamespaces ? 1 : 0}`);
      const g = { ...gRes, nodes: gRes.nodes || [], edges: gRes.edges || [] }; // total_nodes / truncated 也要带到表头
      let trace = { center: null, upstream: [], downstream: [], edges: [] };

      const loadTrace = async () => {
        if (!state.selectedId) {
          trace = { center: null, upstream: [], downstream: [], edges: [] };
          return;
        }
        trace = await api(`/api/v1/kg/trace?node_id=${encodeURIComponent(state.selectedId)}&namespace=${encodeURIComponent(namespace)}&depth=2`);
      };

      const draw = () => {
        const isFocus = state.mode === 'focus' && trace.center;
        // 先放一个空画布量出实际可用宽度（窄屏下溯源卡折到画布下方，宽度随之变化），再按它排泳道
        host.innerHTML = '<div class="kg-grid"><div class="card kg-canvas"></div></div>';
        const avail = Math.max(320, host.querySelector('.kg-canvas').clientWidth - 36);
        const lay = isFocus ? buildFocusLayout(g, trace, avail) : buildGlobalLayout(g, avail);
        const visibleEdges = lay.edges.filter((e) => state.relFilter === 'all' || e.rel === state.relFilter);
        const kw = state.kw.trim().toLowerCase();

        const bands = !isFocus
          ? lay.strands
              .map(
                (st, r) =>
                  `<rect x="6" y="${lay.rowTop[r]}" width="${lay.width - 12}" height="${lay.rowHeights[r] - 8}" rx="12" fill="rgba(20,83,65,0.045)" stroke="rgba(20,83,65,0.2)" stroke-width="1.2"/>` +
                  (st === DEFAULT_STRAND ? '' : `<text x="18" y="${lay.rowTop[r] + 22}" font-size="12.5" font-weight="700" fill="#145341">${esc(st)}</text>`)
              )
              .join('') +
            lay.colTitles
              .map(
                (t, c) =>
                  `<text x="${lay.colX(c)}" y="26" text-anchor="middle" font-size="13" font-weight="700" fill="#1f2937">${esc(t)}</text>`
              )
              .join('')
          : `<text x="${lay.xs[0]}" y="26" text-anchor="middle" font-size="13" font-weight="700" fill="#1b6b54">← 前置 / 涉及概念</text>` +
            `<text x="${lay.xs[1]}" y="26" text-anchor="middle" font-size="13" font-weight="700" fill="#111827">当前焦点节点</text>` +
            `<text x="${lay.xs[2]}" y="26" text-anchor="middle" font-size="13" font-weight="700" fill="#db2777">强关联 / 下游 →</text>`;

        const defs =
          '<defs>' +
          Object.entries(REL_META)
            .map(
              ([k, v]) =>
                `<marker id="mk-${k}" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,1 L9,5 L0,9 z" fill="${v.color}"/></marker>`
            )
            .join('') +
          '</defs>';

        const svgEdges = visibleEdges
          .map((e, idx) => {
            const p1 = lay.pos[e.src];
            const p2 = lay.pos[e.dst];
            if (!p1 || !p2) return '';
            const rm = REL_META[e.rel] || REL_META.CUSTOM;
            const touch = state.selectedId && (e.src === state.selectedId || e.dst === state.selectedId);
            const op = touch ? 1 : state.selectedId && !isFocus ? 0.2 : 0.78;
            const { d, lx, ly } = edgePath(p1, p2, idx);
            return (
              `<g opacity="${op}"><path d="${d}" fill="none" stroke="${rm.color}" stroke-width="${touch ? 2.6 : 1.1 + Math.min(1, e.weight || 0) * 1.2}" stroke-dasharray="${rm.dash}"${rm.arrow === false ? '' : ` marker-end="url(#mk-${e.rel})"`}><title>${esc(rm.label + (e.note ? '：' + e.note : ''))}</title></path>` +
              (isFocus
                ? `<rect x="${lx - 20}" y="${ly - 9}" width="40" height="18" rx="9" fill="#fff" stroke="${rm.color}" stroke-width="1"/><text x="${lx}" y="${ly + 3.5}" text-anchor="middle" font-size="10" font-weight="700" fill="${rm.color}">${esc(rm.label)}</text>`
                : '') +
              '</g>'
            );
          })
          .join('');

        const svgNodes = lay.nodes
          .map((n) => {
            const p = lay.pos[n.id];
            if (!p) return '';
            const isSel = n.id === state.selectedId;
            const match = !kw || n.label.toLowerCase().includes(kw) || (n.strand || '').toLowerCase().includes(kw);
            const op = kw ? (match ? 1 : 0.22) : 1;
            const border = isSel ? '#0f5132' : n.kind === 'domain' ? '#1b6b54' : n.kind === 'concept' ? REL_META.MENTIONS.color : '#334155';
            const fill = isSel ? '#e6f4ef' : n.kind === 'domain' ? '#f0fdf4' : n.kind === 'concept' ? '#f0fdfa' : '#ffffff';
            const badge = n.kind === 'domain' ? '领域' : n.kind === 'concept' ? `概念 · ${n.meta?.doc_count ?? '—'} 篇` : '文档';
            return (
              `<g class="kg-node" data-nid="${esc(n.id)}" transform="translate(${p.x - p.w / 2},${p.y - p.h / 2})" style="cursor:pointer" opacity="${op}"><title>${esc(n.label)}</title>` +
              `<rect width="${p.w}" height="${p.h}" rx="${n.kind === 'concept' ? 22 : 9}" fill="${fill}" stroke="${border}" stroke-width="${isSel ? 2.6 : 1.5}"/>` +
              `<text x="${p.w / 2}" y="19" text-anchor="middle" font-size="12.5" font-weight="700" fill="#111827">${esc(fitLabel(n.label, p.w - 18))}</text>` +
              `<text x="${p.w / 2}" y="35" text-anchor="middle" font-size="10.5" fill="#64748b">${badge}${n.strand && n.strand !== DEFAULT_STRAND ? ` · ${esc(n.strand.slice(0, 10))}` : ''}</text>` +
              '</g>'
            );
          })
          .join('');

        const relCount = {};
        lay.edges.forEach((e) => { relCount[e.rel] = (relCount[e.rel] || 0) + 1; });
        const labelOf = (id) => (g.nodes.find((n) => n.id === id) || {}).label || id;
        const curNode = g.nodes.find((n) => n.id === state.selectedId) || null;
        const inc = curNode ? incidentOf(trace, curNode.id) : { concepts: [], related: [], up: [], down: [] };  // 侧栏不列所属领域
        const relRow = (label, xs) => (xs.length ? `<div style="font-size:12.5px;margin:8px 0"><b>${label}：</b>${xs.map((x) => esc(x.n.label)).join('、')}</div>` : '');
        const userEdges = (trace.edges || []).filter((e) => e.source === 'user');
        const targetOpts = g.nodes
          .filter((n) => !curNode || n.id !== curNode.id)
          .map((n) => `<option value="${esc(n.id)}">[${n.kind === 'doc' ? '文档' : n.kind === 'concept' ? '概念' : '领域'}] ${esc(n.label)}</option>`)
          .join('');

        host.innerHTML = `
          <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px">
            <div class="seg">
              <button data-mode="global" class="${state.mode === 'global' ? 'active' : ''}">全景泳道</button>
              <button data-mode="focus" class="${state.mode === 'focus' ? 'active' : ''}" ${!state.selectedId ? 'disabled' : ''}>上下游溯源 (Focus)</button>
            </div>
            <input id="kg-kw" placeholder="筛选节点关键词..." value="${esc(state.kw)}" style="width:190px"/>
            <select id="kg-rel">
              <option value="all">全部关系</option>
              ${Object.entries(REL_META).map(([k, v]) => `<option value="${k}" ${state.relFilter === k ? 'selected' : ''}>${v.label} · ${relCount[k] || 0}</option>`).join('')}
            </select>
            <button id="kg-add-cpt" class="btn-ghost">+ 新建概念节点</button>
            <span class="muted" style="margin-left:auto;font-size:12px">已展示 ${g.nodes.length}${g.truncated ? ` / 共 ${g.total_nodes}` : ''} 节点 · ${lay.edges.length} 条关系边${g.truncated ? '（大库聚合模式，点节点展开子图）' : ''}</span>
          </div>
          <div class="kg-grid">
            <div class="card kg-canvas">
              ${
                g.nodes.length === 0
                  ? '<div class="empty">当前空间暂无图谱节点，先去「知识库」导入文档或新建概念节点。</div>'
                  : `<svg width="${lay.width}" height="${lay.height}" viewBox="0 0 ${lay.width} ${lay.height}" style="display:block;margin:0 auto">${defs}${bands}${svgEdges}${svgNodes}</svg>`
              }
            </div>
            <div class="card">
              <h4 style="margin:0 0 10px">节点溯源与人工连边</h4>
              ${
                !curNode
                  ? '<div class="muted" style="font-size:13px">点击左侧任意节点查看上下游依赖，或建立显式语义边。</div>'
                  : `
                  <div style="margin-bottom:10px">
                    <span class="badge">${esc(curNode.kind)}</span>
                    <b style="margin-left:6px">${esc(curNode.label)}</b>
                    ${curNode.kind === 'doc' && curNode.ref_id ? `<div style="margin-top:8px"><button id="kg-open-doc" class="btn-primary" style="width:100%">打开原件阅读器</button></div>` : ''}
                  </div>
                  ${relRow('涉及概念', inc.concepts)}${relRow('强关联', inc.related)}${relRow('上游前置', inc.up)}${relRow('下游延伸', inc.down)}${![...inc.concepts, ...inc.related, ...inc.up, ...inc.down].length ? '<div class="muted" style="font-size:12.5px;margin:8px 0">暂无关联：可在下方建立显式语义边。</div>' : ''}
                  <div style="border-top:1px solid var(--line);margin:12px 0;padding-top:10px">
                    <div style="font-size:12px;font-weight:700;margin-bottom:6px">新增有向语义边（从当前节点出发）</div>
                    <select id="kg-dst" style="width:100%;margin-bottom:6px">${targetOpts}</select>
                    <select id="kg-new-rel" style="width:100%;margin-bottom:6px">
                      ${Object.entries(REL_META).map(([k, v]) => `<option value="${k}">${v.label} (${k})</option>`).join('')}
                    </select>
                    <input id="kg-note" placeholder="关系备注（可选）" style="width:100%;margin-bottom:8px"/>
                    <button id="kg-save-edge" class="btn-primary" style="width:100%">保存语义边</button>
                  </div>
                  ${
                    userEdges.length
                      ? `<div style="border-top:1px solid var(--line);margin-top:10px;padding-top:8px;font-size:12px"><b>人工维护的边</b>${userEdges
                          .map((e) => `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:5px"><span style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(labelOf(e.src))} → ${esc(labelOf(e.dst))}">${esc(labelOf(e.src))} —${esc((REL_META[e.rel] || REL_META.CUSTOM).label)}→ ${esc(labelOf(e.dst))}</span><button class="btn-danger-xs kg-del-edge" data-eid="${esc(e.id)}">删</button></div>`)
                          .join('')}</div>`
                      : ''
                  }
                `
              }
            </div>
          </div>
        `;

        host.querySelectorAll('.kg-node').forEach((el) => {
          el.onclick = async () => {
            state.selectedId = el.getAttribute('data-nid') || '';
            await loadTrace();
            draw();
          };
        });
        host.querySelectorAll('[data-mode]').forEach((btn) => {
          btn.onclick = async () => {
            state.mode = btn.getAttribute('data-mode');
            if (state.mode === 'focus' && state.selectedId) await loadTrace();
            draw();
          };
        });
        const kwEl = host.querySelector('#kg-kw');
        if (kwEl) kwEl.oninput = (e) => { state.kw = e.target.value; draw(); };
        const relEl = host.querySelector('#kg-rel');
        if (relEl) relEl.onchange = (e) => { state.relFilter = e.target.value; draw(); };
        const openBtn = host.querySelector('#kg-open-doc');
        if (openBtn && curNode && curNode.ref_id) openBtn.onclick = () => onOpenDoc(curNode.ref_id);
        const addCptBtn = host.querySelector('#kg-add-cpt');
        if (addCptBtn) {
          addCptBtn.onclick = async () => {
            const label = prompt('输入新概念节点名称：');
            if (!label || !label.trim()) return;
            const strand = prompt('所属领域泳道（默认 未分类）：', '核心架构') || '未分类';
            await api('/api/v1/kg/nodes', {
              method: 'POST',
              body: JSON.stringify({ namespace, kind: 'concept', label: label.trim(), strand: strand.trim() }),
            });
            window.LumaKG.render(host, opts);
          };
        }
        const saveEdgeBtn = host.querySelector('#kg-save-edge');
        if (saveEdgeBtn && curNode) {
          saveEdgeBtn.onclick = async () => {
            const dst = host.querySelector('#kg-dst').value;
            const rel = host.querySelector('#kg-new-rel').value;
            const note = host.querySelector('#kg-note').value;
            if (!dst) return;
            await api('/api/v1/kg/edges', {
              method: 'POST',
              body: JSON.stringify({ namespace, src: curNode.id, dst, rel, note }),
            });
            window.LumaKG.render(host, { ...opts, focusNodeId: curNode.id });
          };
        }
        host.querySelectorAll('.kg-del-edge').forEach((b) => {
          b.onclick = async () => {
            await api(`/api/v1/kg/edges/${encodeURIComponent(b.getAttribute('data-eid'))}`, { method: 'DELETE' });
            window.LumaKG.render(host, { ...opts, focusNodeId: state.selectedId });
          };
        });
      };

      await loadTrace();
      draw();
    },
  };
})();
