/* Markdown 渲染器：零构建、全转义、安全链接、KaTeX 公式，
   并为「阅读原文」补齐嵌套列表、列表续行、中文软换行与块级行号锚点（供检索命中片段定位高亮）。 */
(function () {
  'use strict';

  const HEADING = /^(#{1,6})\s+(.+)$/;
  const TABLE_DIVIDER = /^\s*\|?[\s:-]+\|[\s|:-]*$/;
  const HTML_BREAK = /<br[ \t]*\/?>/i;
  const LEADING_BREAK = new RegExp('^' + HTML_BREAK.source, 'i');
  const TRAILING_BREAK = new RegExp(HTML_BREAK.source + '$', 'i');
  const INLINE_BREAK = new RegExp(HTML_BREAK.source, 'iy');
  const HR_RE = /^(-{3,}|\*{3,}|_{3,})$/;
  const LIST_RE = /^(\s*)([-*+]|\d+[.)])([ \t]+)(.*)$/;
  const IMAGE_RE = /^!\[([^\]]*)\]\(([^)]+)\)$/;
  const INLINE_IMAGE_RE = /^!\[([^\]]*)\]\(([^)]+)\)/;
  // 内联：加粗 / 删除线 / 斜体 / 链接 /（启用时）引用角标 [1]、[1, 2]
  const STICKY = /(\*\*(.+?)\*\*|~~(.+?)~~|\*([^*\n]+)\*|\[([^\]]+)\]\(([^)]+)\))/y;
  const STICKY_CITE = /(\*\*(.+?)\*\*|~~(.+?)~~|\*([^*\n]+)\*|\[([^\]]+)\]\(([^)]+)\)|\[([1-9]\d{0,2}(?:\s*[,，、]\s*[1-9]\d{0,2})*)\](?!\(|:|\[))/y;
  const CJK = '[\\u2e80-\\u9fff\\uff00-\\uffef\\u3000-\\u303f\\u2010-\\u2027]';
  const CJK_TAIL = new RegExp(CJK + '$');
  const CJK_HEAD = new RegExp('^' + CJK);

  const esc = (s) =>
    String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');

  // ── 公式（display 块 + 三种行内定界符 + 货币金额防误判） ──
  function katexHtml(expr, displayMode) {
    const trimmed = expr.trim();
    if (!trimmed || !window.katex) return '';
    try {
      return window.katex.renderToString(trimmed, { displayMode, throwOnError: false, strict: false, output: 'htmlAndMathml' });
    } catch {
      return '';
    }
  }

  function consumeMathBlock(lines, i, to) {
    const t = lines[i].trim();
    const close = t.startsWith('$$') ? '$$' : t.startsWith('\\[') ? '\\]' : null;
    if (!close) return null;
    if (t.length > 4 && t.endsWith(close) && !t.endsWith('\\' + close)) return { end: i + 1, expr: t.slice(2, -close.length) };
    for (let j = i + 1; j < to; j++) {
      const jt = lines[j].trim();
      if (jt.endsWith(close) && !jt.endsWith('\\' + close)) {
        return { end: j + 1, expr: [t.slice(2), ...lines.slice(i + 1, j), jt.slice(0, -close.length)].join('\n') };
      }
    }
    return null;
  }

  function matchInlineMath(text, pos) {
    if (pos > 0 && text[pos - 1] === '\\') return null;
    if (text.startsWith('$$', pos) || text.startsWith('\\(', pos)) {
      const close = text[pos] === '$' ? '$$' : '\\)';
      for (let i = pos + 2; i < text.length - 1; i++) {
        if (text.startsWith(close, i)) {
          const expr = text.slice(pos + 2, i);
          return expr.trim() ? { end: i + close.length, expr } : null;
        }
        if (text[i] === '\\' && i + 1 < text.length) i++; // 跳过转义对（须先判闭合定界符）
      }
      return null;
    }
    if (text[pos] !== '$') return null;
    const next = text[pos + 1];
    if (!next || /\s/.test(next)) return null;
    for (let i = pos + 1; i < text.length; i++) {
      if (text[i] === '\n') return null;
      if (text[i] === '\\' && i + 1 < text.length) {
        i++;
        continue;
      }
      if (text[i] === '$') {
        if (text[i + 1] === '$' || /\s/.test(text[i - 1])) return null;
        if (text[i + 1] && /\d/.test(text[i + 1])) return null;
        const expr = text.slice(pos + 1, i);
        if (!expr) return null;
        // 同一行内的多个货币数字（如 "$100，公式"）不是公式
        if (/^\d/.test(expr) && /[\s，。；：、]/.test(expr) && !/[\\^_=+\-*/<>|{}]/.test(expr)) return null;
        return { end: i + 1, expr };
      }
    }
    return null;
  }

  // ── 安全出口：外链过不了 safeHref 即降级为纯文本；图片仅放行本地 API / data:image（可选放行远程） ──
  function safeHref(raw) {
    const href = String(raw || '').trim();
    if (/[\\\u0000-\u001f\u007f]/.test(href)) return null;
    return /^https?:\/\//i.test(href) || (href.startsWith('/') && !href.startsWith('//')) ? href : null;
  }

  function safeImageSrc(raw, allowRemoteImages) {
    const src = String(raw || '').trim();
    if (src.startsWith('/api/v1/') || (allowRemoteImages && /^https?:\/\//i.test(src)) || /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,/i.test(src)) return src;
    return null;
  }

  // ── 表格（表头 + 分隔行识别，<br> 续行跨行合并） ──
  const parseTableCells = (row) => row.replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());

  function readTable(lines, start, to) {
    const header = lines[start].trim();
    if (!header.includes('|') || start + 1 >= to || !TABLE_DIVIDER.test(lines[start + 1])) return null;
    const headers = parseTableCells(header);
    const rows = [];
    let end = start + 2;
    while (end < to) {
      const row = lines[end].trim();
      if (!row.includes('|') || row.startsWith('```') || row.startsWith('>')) break;
      const cells = parseTableCells(row);
      end++;
      if (row.startsWith('|') && cells.length <= headers.length && TRAILING_BREAK.test(row)) {
        let joined = row;
        let next = end;
        while (TRAILING_BREAK.test(joined)) {
          while (next < to && !lines[next].trim()) next++;
          const cont = next < to ? lines[next].trim() : '';
          if (!LEADING_BREAK.test(cont)) break;
          joined += cont;
          next++;
        }
        const joinedCells = parseTableCells(joined);
        if (joined.endsWith('|') && joinedCells.length === headers.length) {
          rows.push(joinedCells);
          end = next;
          continue;
        }
      }
      rows.push(cells);
    }
    return { headers, rows, end };
  }

  // ── 列表：按缩进识别嵌套，续行并入所属列表项（朴素实现会拍平并断开，读长文失真） ──
  function indentOf(spaces) {
    let n = 0;
    for (const ch of spaces) n += ch === '\t' ? 4 - (n % 4) : 1;
    return n;
  }

  function itemAt(line) {
    const m = LIST_RE.exec(line);
    return m ? { indent: indentOf(m[1]), ordered: /\d/.test(m[2][0]), num: parseInt(m[2], 10), content: m[4], pad: indentOf(m[1]) + m[2].length + m[3].length } : null;
  }

  function lineIndent(line) {
    return indentOf(/^[ \t]*/.exec(line)[0]);
  }

  function nextText(lines, i, to) {
    while (i < to && !lines[i].trim()) i++;
    return i;
  }

  // 一个列表项 = 首行文本 + 去缩进的续行与嵌套子列表，交由块解析器递归处理
  function collectItem(lines, src, i, to) {
    const it = itemAt(lines[i]);
    const sub = [it.content];
    const subSrc = [src[i]];
    let j = i + 1;
    while (j < to) {
      const line = lines[j];
      if (!line.trim()) {
        const k = nextText(lines, j, to);
        const m = k < to ? itemAt(lines[k]) : null;
        if (k >= to || (m && m.indent <= it.indent) || (!m && lineIndent(lines[k]) < it.pad)) break;
      } else {
        const m = itemAt(line);
        if (m && m.indent <= it.indent) break; // 兄弟项或更外层项：本项结束
        sub.push(line.slice(Math.min(lineIndent(line), it.pad)));
        subSrc.push(src[j]);
      }
      j++;
    }
    return { sub, subSrc, start: src[i], end: src[j - 1] + 1, next: j };
  }

  function parseList(lines, src, i, to) {
    const first = itemAt(lines[i]);
    const sibling = (line) => {
      const m = itemAt(line);
      return !!m && Math.abs(m.indent - first.indent) <= 1 && m.ordered === first.ordered;
    };
    const items = [];
    let j = i;
    while (j < to && sibling(lines[j])) {
      const it = collectItem(lines, src, j, to);
      items.push(it);
      j = it.next;
      if (j < to && !lines[j].trim()) {
        const k = nextText(lines, j, to);
        if (k < to && sibling(lines[k])) j = k; // 列表项之间的空行：松散列表，继续
        else break;
      }
    }
    return { kind: 'list', ordered: first.ordered, num: first.num, items, start: src[i], end: src[j - 1] + 1 };
  }

  // 中文软换行：两侧都是全角字符时直接相接，否则以空格相连
  function joinSoft(parts) {
    return parts.reduce((acc, p) => (!acc ? p : CJK_TAIL.test(acc) && CJK_HEAD.test(p) ? acc + p : acc + ' ' + p), '');
  }

  // ── 块级解析：每个块携带原文行号区间 [start, end) ──
  function parseBlocks(lines, src = lines.map((_, k) => k), from = 0, to = lines.length) {
    const isBlockStart = (k) => {
      const t = lines[k].trim();
      return !!t && (t.startsWith('```') || t.startsWith('>') || !!HEADING.test(t) || !!HR_RE.test(t) || !!IMAGE_RE.test(t) || !!consumeMathBlock(lines, k, to) || !!readTable(lines, k, to) || !!LIST_RE.test(lines[k]));
    };
    const out = [];
    let i = from;
    while (i < to) {
      const raw = lines[i];
      const t = raw.trim();
      if (!t) {
        i++;
        continue;
      }
      const s = src[i];
      const math = t.startsWith('$$') || t.startsWith('\\[') ? consumeMathBlock(lines, i, to) : null;
      const img = IMAGE_RE.exec(t);
      const h = HEADING.exec(t);
      const table = math || img || h ? null : readTable(lines, i, to);
      let j = i + 1;
      if (t.startsWith('```')) {
        while (j < to && !lines[j].trim().startsWith('```')) j++;
        out.push({ kind: 'code', lang: t.slice(3).trim(), code: lines.slice(i + 1, j).join('\n'), start: s, end: src[j - 1] + 1 });
        i = j < to ? j + 1 : j;
        continue;
      }
      if (math) {
        out.push({ kind: 'math', expr: math.expr, raw: lines.slice(i, math.end).join('\n'), start: s, end: src[math.end - 1] + 1 });
        i = math.end;
      } else if (img) {
        let caption = '';
        if (j < to && /^\*[^*]+\*$/.test(lines[j].trim())) caption = lines[j++].trim().slice(1, -1);
        out.push({ kind: 'image', alt: img[1], src: img[2], caption, start: s, end: src[j - 1] + 1 });
        i = j;
      } else if (HR_RE.test(t)) {
        out.push({ kind: 'hr', start: s, end: s + 1 });
        i++;
      } else if (h) {
        out.push({ kind: 'heading', level: Math.min(h[1].length, 4), text: h[2], start: s, end: s + 1 });
        i++;
      } else if (t.startsWith('>')) {
        const paras = [[]];
        while (j < to && lines[j].trim().startsWith('>')) {
          const q = lines[j].trim().replace(/^>\s?/, '').trim();
          if (q) paras[paras.length - 1].push(q);
          else if (paras[paras.length - 1].length) paras.push([]);
          j++;
        }
        out.push({ kind: 'quote', paras: paras.filter((p) => p.length).map(joinSoft), start: s, end: src[j - 1] + 1 });
        i = j;
      } else if (table) {
        out.push({ kind: 'table', headers: table.headers, rows: table.rows, start: s, end: src[table.end - 1] + 1 });
        i = table.end;
      } else if (LIST_RE.test(raw)) {
        const list = parseList(lines, src, i, to);
        out.push(list);
        i = list.end;
      } else {
        const plines = [t];
        while (j < to && lines[j].trim() && !isBlockStart(j)) plines.push(lines[j++].trim());
        out.push({ kind: 'paragraph', text: joinSoft(plines), start: s, end: src[j - 1] + 1 });
        i = j;
      }
    }
    return out;
  }

  // ── 内联渲染：输出经转义的安全 HTML ──
  function renderInline(text, opts, depth = 0) {
    const re = opts.onCite ? STICKY_CITE : STICKY;
    let html = '';
    let pos = 0;
    let plain = 0;
    const flush = (end) => {
      if (end > plain) html += esc(text.slice(plain, end));
    };
    while (pos < text.length) {
      const ch = text[pos];
      if (ch === '<') {
        INLINE_BREAK.lastIndex = pos;
        if (INLINE_BREAK.test(text)) {
          flush(pos);
          html += '<br>';
          pos = plain = INLINE_BREAK.lastIndex;
          continue;
        }
      }
      if (ch === '\\' && text[pos + 1] === '$') {
        flush(pos);
        html += '$';
        pos += 2;
        plain = pos;
        continue;
      }
      if (ch === '`') {
        const close = text.indexOf('`', pos + 1);
        if (close > pos + 1 && !text.slice(pos + 1, close).includes('\n')) {
          flush(pos);
          html += '<code class="md-code">' + esc(text.slice(pos + 1, close)) + '</code>';
          pos = close + 1;
          plain = pos;
          continue;
        }
      }
      if (ch === '$' || (ch === '\\' && text[pos + 1] === '(')) {
        const math = matchInlineMath(text, pos);
        const out = math ? katexHtml(math.expr, false) : '';
        if (out) {
          flush(pos);
          html += '<span class="md-math-inline">' + out + '</span>';
          pos = math.end;
          plain = pos;
          continue;
        }
      }
      if (ch === '*' || ch === '~' || ch === '[' || ch === '!') {
        const img = ch === '!' ? INLINE_IMAGE_RE.exec(text.slice(pos)) : null;
        if (img) {
          const src = safeImageSrc(img[2], opts.allowRemoteImages);
          flush(pos);
          html += src ? '<img class="md-img" src="' + esc(src) + '" alt="' + esc(img[1] || '配图') + '" loading="lazy">' : esc(img[1] || '');
          pos += img[0].length;
          plain = pos;
          continue;
        }
        re.lastIndex = pos;
        const m = ch !== '!' && re.exec(text);
        if (m && m.index === pos) {
          const end = re.lastIndex; // 须在递归前取出：递归复用同一粘性正则，会改写 lastIndex
          flush(pos);
          const inner = (s) => (depth < 4 ? renderInline(s, opts, depth + 1) : esc(s));
          if (m[2] !== undefined) html += '<strong>' + inner(m[2]) + '</strong>';
          else if (m[3] !== undefined) html += '<del>' + inner(m[3]) + '</del>';
          else if (m[4] !== undefined) html += '<em>' + inner(m[4]) + '</em>';
          else if (m[5] !== undefined) {
            const href = safeHref(m[6]);
            html += href
              ? '<a class="md-link" href="' + esc(href) + '" target="_blank" rel="noreferrer">' + inner(m[5]) + '</a>'
              : '<span class="md-link">' + inner(m[5]) + '</span>';
          } else {
            // 引用角标 [1] / [1, 2]：点击由宿主页面接管（定位右侧来源）
            html += m[7].split(/\s*[,，、]\s*/).map((n) => '<button type="button" class="md-cite" data-cite="' + n + '" title="查看来源 ' + n + '">' + n + '</button>').join('');
          }
          pos = end;
          plain = pos;
          continue;
        }
      }
      pos++;
    }
    flush(text.length);
    return html;
  }

  function codePre(code, lang) {
    return '<pre class="md-pre">' + (lang ? '<div class="md-pre-lang">' + esc(lang) + '</div>' : '') + '<code>' + esc(code) + '</code></pre>';
  }

  const anchor = (b) => ' data-s="' + b.start + '" data-e="' + b.end + '"';

  function wrapped(b, opts) {
    const html = blockHtml(b, opts);
    return opts.anchors ? '<div class="md-blk"' + anchor(b) + '>' + html + '</div>' : html;
  }

  function blockHtml(b, opts) {
    const inline = (s) => renderInline(s, opts);
    switch (b.kind) {
      case 'code':
        return codePre(b.code, b.lang);
      case 'math': {
        const out = katexHtml(b.expr, true);
        return out ? '<div class="md-math-block">' + out + '</div>' : codePre(b.raw, '');
      }
      case 'image': {
        const src = safeImageSrc(b.src, opts.allowRemoteImages);
        if (!src) return '<p class="md-p">' + esc(b.alt || '图片') + (opts.allowRemoteImages ? ' · 图片地址不可用' : ' · 预览未加载此图片') + '</p>';
        return '<figure class="md-figure"><img src="' + esc(src) + '" alt="' + esc(b.alt || b.caption || '配图') + '" loading="lazy">' + ((b.caption || b.alt) ? '<figcaption>' + esc(b.caption || b.alt) + '</figcaption>' : '') + '</figure>';
      }
      case 'hr':
        return '<hr class="md-hr">';
      case 'heading':
        return '<h' + b.level + ' class="md-h' + b.level + '">' + inline(b.text) + '</h' + b.level + '>';
      case 'quote':
        return '<blockquote class="md-quote">' + b.paras.map((p) => '<p>' + inline(p) + '</p>').join('') + '</blockquote>';
      case 'table':
        return '<div class="md-tablewrap"><table class="md-table"><thead><tr>' + b.headers.map((h) => '<th>' + inline(h) + '</th>').join('') + '</tr></thead><tbody>' +
          b.rows.map((r) => '<tr>' + b.headers.map((_, ci) => '<td>' + inline(r[ci] || '') + '</td>').join('') + '</tr>').join('') + '</tbody></table></div>';
      case 'list': {
        const tag = b.ordered ? 'ol' : 'ul';
        // 每项都以引用角标开头（如本地检索结果清单）：角标即序号，去掉项目符号并悬挂缩进
        const citeList = !!opts.onCite && !b.ordered && b.items.length > 0 && b.items.every((it) => /^\[(?:[1-9]\d{0,2})(?:\s*[,，、]\s*[1-9]\d{0,2})*\](?!\]|\()/.test((it.sub && it.sub[0].trim()) || ''));
        return '<' + tag + ' class="md-list' + (citeList ? ' md-cites' : '') + '"' + (b.ordered && b.num > 1 ? ' start="' + b.num + '"' : '') + '>' + b.items.map((it) => {
          const kids = parseBlocks(it.sub, it.subSrc);
          // 紧凑列表项直接内联；含嵌套列表或多个段落的项保留块结构
          const body = kids.length === 1 && kids[0].kind === 'paragraph' ? inline(kids[0].text) : kids.map((k) => wrapped(k, opts)).join('');
          return '<li' + (opts.anchors ? ' class="md-item"' + anchor(it) : '') + '>' + body + '</li>';
        }).join('') + '</' + tag + '>';
      }
      default:
        return '<p class="md-p">' + inline(b.text) + '</p>';
    }
  }

  // ── 对外 API ──
  const toLines = (content) => String(content || '').replace(/\r\n/g, '\n').split('\n');

  function render(content, opts = {}) {
    const o = { compact: false, allowRemoteImages: true, anchors: false, onCite: null, ...opts };
    const root = document.createElement('div');
    root.className = 'md-view' + (o.compact ? ' compact' : '');
    root.innerHTML = parseBlocks(toLines(content)).map((b) => wrapped(b, o)).join('');
    if (o.onCite) {
      root.addEventListener('click', (e) => {
        const chip = e.target.closest('.md-cite');
        if (chip) o.onCite(Number(chip.dataset.cite));
      });
    }
    return root;
  }

  /** 标记与原文行号区间 [startLine, endLine] 相交的最小块；返回标记数。 */
  function markLines(root, startLine, endLine) {
    root.querySelectorAll('.is-hit').forEach((el) => el.classList.remove('is-hit'));
    if (!startLine) return 0;
    const hit = (el) => Number(el.dataset.s) <= endLine && Number(el.dataset.e) > startLine - 1;
    let n = 0;
    root.querySelectorAll('[data-s]').forEach((el) => {
      if (hit(el) && !Array.from(el.querySelectorAll('[data-s]')).some(hit)) {
        el.classList.add('is-hit');
        n++;
      }
    });
    return n;
  }

  window.LumaMD = { render, inline: renderInline, parse: (content) => parseBlocks(toLines(content)), parseLines: parseBlocks, markLines, esc };
})();
