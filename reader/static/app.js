// Everything the pages do beyond plain HTML: day headings, read marks and menus on the list; print touches
// and margin notes on an article; confirmations on the Sources page.
// Keyboard shortcuts. List: j/k move, o/Enter open. Article: u back to the feed, m mark unread, s star, v original.
(() => {
  const OPENING_WORDS = 5;  // of an article, set in small capitals
  const typing = (e) => /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName);
  // Day headings for lists in publication order, like the sections of a printed table of contents.
  const list = document.querySelector('.items.by-day');
  if (list) {
    const today = new Date().toDateString(), yesterday = new Date(Date.now() - 864e5).toDateString();
    let last = null;
    for (const row of list.querySelectorAll('.item')) {
      const date = new Date(Number(row.dataset.published) * 1000);
      if (date.toDateString() === last) continue;
      last = date.toDateString();
      const heading = document.createElement('li');
      heading.className = 'day';
      const long = date.toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric',
        ...(date.getFullYear() === new Date().getFullYear() ? {} : { year: 'numeric' }) });
      heading.textContent = last === today ? `Today · ${long}` : last === yesterday ? `Yesterday · ${long}` : long;
      row.before(heading);
    }
  }
  // Going back to the list shows the browser's saved copy of it, from before an article was opened, so
  // the articles opened since are remembered for this tab and marked read when the list comes back.
  const OPENED = 'reader-opened';
  const opened = () => new Set(JSON.parse(sessionStorage.getItem(OPENED) || '[]'));
  const remember = (set) => sessionStorage.setItem(OPENED, JSON.stringify([...set].slice(-500)));
  const markRead = (row) => {
    if (row.classList.contains('read')) return;
    row.classList.add('read');
    const mark = document.createElement('span');
    mark.className = 'read-mark';
    mark.textContent = 'read';
    const meta = row.querySelector('.meta');
    meta?.insertBefore(mark, meta.querySelector('.more-menu'));
  };
  document.addEventListener('click', (e) => {
    const row = e.target.closest('.item-link')?.closest('.item');
    if (!row?.dataset.id) return;
    const set = opened(); set.add(row.dataset.id); remember(set);
    markRead(row);
  });
  window.addEventListener('pageshow', (e) => {
    const nav = performance.getEntriesByType('navigation')[0];
    if (!e.persisted && nav?.type !== 'back_forward') return;
    const set = opened();
    for (const row of document.querySelectorAll('.item[data-id]')) if (set.has(row.dataset.id)) markRead(row);
  });
  // "Mark unread" on an article: forget it, so going back doesn't mark it read again.
  document.getElementById('unread')?.addEventListener('click', () => {
    const id = location.pathname.match(/^\/item\/(\d+)/)?.[1];
    if (id) { const set = opened(); set.delete(id); remember(set); }
  });
  const items = [...document.querySelectorAll('.item')];
  let at = -1;
  const select = (n) => {
    if (!items.length) return;
    items[at]?.classList.remove('selected');
    at = Math.max(0, Math.min(items.length - 1, n));
    items[at].classList.add('selected');
    items[at].scrollIntoView({ block: 'nearest' });
  };
  document.addEventListener('keydown', (e) => {
    if (typing(e) || e.metaKey || e.ctrlKey || e.altKey) return;
    if (items.length) {
      if (e.key === 'j') select(at + 1);
      else if (e.key === 'k') select(at - 1);
      else if ((e.key === 'o' || e.key === 'Enter') && at >= 0) items[at].querySelector('.item-link').click();
    } else if (document.querySelector('.reading')) {
      if (e.key === 'm') document.getElementById('unread').click();
      else if (e.key === 's') document.getElementById('star').click();
      else if (e.key === 'v') document.getElementById('original')?.click();
      else if (e.key === 'u') location.href = '/';
    }
  });
  // Unsubscribe from the "…" menu without reloading, so the list keeps its scroll position:
  // ask, tell the server, then drop that source's rows from the page.
  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('form.unsubscribe');
    if (!form) return;
    e.preventDefault();
    if (!confirm(`Unsubscribe from ${form.dataset.name}? Its posts are removed from the reader.`)) return;
    // getAttribute: the button is named "action", which hides form.action.
    const response = await fetch(form.getAttribute('action'), { method: 'POST', body: new URLSearchParams({ action: 'unsubscribe' }) });
    if (!response.ok) throw new Error(`Unsubscribe failed: ${response.status}`);
    const source = form.closest('.item').dataset.source;
    for (const row of document.querySelectorAll(`.item[data-source="${source}"]`)) row.remove();
    dropEmptyDays();
  });
  // Delete one email from the "…" menu, the same way.
  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('form.delete-item');
    if (!form) return;
    e.preventDefault();
    if (!confirm(`Delete “${form.dataset.title}”?`)) return;
    const response = await fetch(form.getAttribute('action'), { method: 'POST', body: new URLSearchParams({ action: 'delete' }) });
    if (!response.ok) throw new Error(`Delete failed: ${response.status}`);
    form.closest('.item').remove();
    dropEmptyDays();
  });
  // Sources page: buttons that ask first, and an OPML file that is sent as soon as it is chosen.
  document.addEventListener('click', (e) => {
    const ask = e.target.closest('button[data-confirm]')?.dataset.confirm;
    if (ask && !confirm(ask)) e.preventDefault();
  });
  document.querySelector('input[name=opml]')?.addEventListener('change', (e) => e.target.form.submit());
  // A day heading left with no entries under it goes too.
  function dropEmptyDays() {
    for (const day of document.querySelectorAll('.day')) {
      if (!day.nextElementSibling?.classList.contains('item')) day.remove();
    }
  }
  // Margin notes. Each footnote's text is copied into a .sidenote right after its mark in the text;
  // the stylesheet shows these in the right margin on wide pages and the end-of-article notes otherwise.
  const content = document.querySelector('.content');
  if (content) {
    // Print touches, done before the margin notes are copied so the copies carry them.
    // A block quotation that arrives wholly in italics is set in roman: the indent and smaller size mark it.
    for (const p of content.querySelectorAll('blockquote p')) {
      const italic = [...p.querySelectorAll(':scope > em, :scope > i')];
      const outside = [...p.childNodes].filter((n) => !italic.includes(n)).map((n) => n.textContent).join('');
      if (italic.length && !/[^\s“”"‘’'.,…—–-]/.test(outside)) italic.forEach((el) => el.classList.add('roman'));
    }
    // Acronyms and other runs of capitals in small capitals (see smallCaps below). Not in headings, captions
    // or monospaced text. Baskervville's italic has no small capitals, so in italics (which is also how bold
    // is set) they are imitated: the stylesheet shrinks the italic capitals and thickens them a little.
    const notCaps = 'h1, h2, h3, h4, h5, h6, code, pre, kbd, figcaption, .image-caption, .pullquote, .footnote-anchor, .footnote-number, script, style';
    const walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT, {
      acceptNode: (node) => /[A-Z][A-Z.&’'-]/.test(node.data) && !node.parentElement.closest(notCaps)
        ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT,
    });
    const texts = [];
    while (walker.nextNode()) texts.push(walker.currentNode);
    for (const node of texts) {
      const parts = smallCaps(node.data);
      if (parts.length < 2) continue;
      const italic = getComputedStyle(node.parentElement).fontStyle === 'italic';
      node.replaceWith(...parts.map((part, n) => {
        if (n % 2 === 0) return part;
        const span = document.createElement('span');
        span.className = italic ? 'caps imitated' : 'caps';
        span.textContent = part;
        return span;
      }));
    }
    // The opening words in small capitals, on the first real paragraph of text. Skips epigraphs and other
    // lines wholly in italics. The words are wrapped in spans, not styled with ::first-line: a line restyled
    // after it has been broken can come out wider than the column.
    const lede = [...content.querySelectorAll('p')].find((p) => p.textContent.trim().length > 40
      && !p.closest('blockquote, figure, .pullquote, .footnote, li, table, .captioned-image-container, .twitter-embed')
      && ![...p.querySelectorAll('em, i')].some((el) => el.textContent.trim() === p.textContent.trim()));
    if (lede) {
      const words = document.createTreeWalker(lede, NodeFilter.SHOW_TEXT);
      const texts = [];
      while (words.nextNode()) texts.push(words.currentNode);
      let left = OPENING_WORDS;
      for (const node of texts) {
        if (left <= 0) break;
        if (node.parentElement.closest('.footnote-anchor')) continue;
        // As many of this node's words as are still wanted, with the spaces before them.
        const taken = node.data.match(new RegExp(`^(?:\\s*\\S+){0,${left}}`))[0];
        left -= taken.trim() ? taken.trim().split(/\s+/).length : 0;
        const span = document.createElement('span');
        span.className = 'opening';
        span.textContent = taken;
        node.replaceWith(span, node.data.slice(taken.length));
      }
    }
    // Hang an opening quotation mark into the margin on paragraphs that aren't indented.
    for (const p of content.querySelectorAll('p')) {
      if (/^\s*[“‘"']/.test(p.textContent) && getComputedStyle(p).textIndent === '0px') p.classList.add('hang');
    }
    for (const mark of content.querySelectorAll('a.footnote-anchor[href^="#footnote-"]')) {
      const target = document.getElementById(mark.getAttribute('href').slice(1));
      const body = target?.closest('.footnote')?.querySelector('.footnote-content');
      if (!body) continue;
      const note = document.createElement('span');
      note.className = 'sidenote';
      const number = document.createElement('sup');
      number.textContent = mark.textContent;
      note.append(number, ...[...body.childNodes].map((node) => node.cloneNode(true)));
      mark.after(note);
      content.classList.add('has-sidenotes');
    }
  }
  // Footnote marks and their back-links jump within the page without adding to the history,
  // so the back button leaves the article instead of retracing jumps.
  document.addEventListener('click', (e) => {
    const link = e.target.closest('.content a[href^="#"]');
    if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    location.replace(link.getAttribute('href'));
  });
  // Open a "…" menu toward whichever side of the page has room for it.
  document.addEventListener('toggle', (e) => {
    const menu = e.target;
    if (!menu.matches?.('.more-menu') || !menu.open) return;
    const box = menu.querySelector('.menu-box');
    box.style.left = '0'; box.style.right = 'auto';
    if (box.getBoundingClientRect().right > document.documentElement.clientWidth - 8) { box.style.left = 'auto'; box.style.right = '0'; }
  }, true);
  // Close an open "…" menu when clicking elsewhere.
  document.addEventListener('click', (e) => {
    for (const menu of document.querySelectorAll('.more-menu[open]')) if (!menu.contains(e.target)) menu.open = false;
  });
  // Splits text into pieces that alternate ordinary, small capitals, ordinary, ... (so one piece means none).
  // Small capitals go to:
  //   whole words in capitals, with any digits (NASA, B2B, CO2, MI6), before a plural or possessive s (CEOs);
  //   the capitals of a word with an ending added (NIMBYism, QTing) or a lowercase start (OpenAI, ChatGPT),
  //     but not a word that merely runs two names together (JPMorgan, NYTimes);
  //   initials with full stops (A.I., N.S.A.), except a person's two initials before a surname (T.S. Eliot);
  //   a letter hyphened to capitals (D-NJ, C-SPAN), and a lone I or A among shouted words.
  // Roman numerals stay as capitals (Type II, Louis XIV), so they match a lone I or V beside them.
  function smallCaps(text) {
    const token = /(?<![A-Za-z.])(?:[A-Z]\.){2,}|(?<![A-Za-z0-9’'.-])[AI](?= [A-Z]{2})|(?:(?<![A-Za-z0-9-])[A-Z]-)?(?<![A-Z0-9&’'])[A-Z](?:[A-Z0-9&]|[’'](?=[A-Z]))*[A-Z]\d*/g;
    const ending = /^(?:s|es|ism|isms|ist|ists|ing|ed|er|ers|ery|ify|ish|y|ize|ized|ness|esque)?(?![A-Za-z0-9_])/;
    const roman = /^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$/;
    const places = /^(?:U\.S\.|U\.K\.|U\.N\.|E\.U\.|D\.C\.|A\.I\.|L\.A\.|N\.Y\.)$/;
    const parts = [];
    let done = 0;
    for (const match of text.matchAll(token)) {
      const word = match[0], before = text[match.index - 1] ?? '', after = text.slice(match.index + word.length);
      let caps;
      if (word.includes('.')) {
        // Two initials before a capitalised word are a person's (W.H. Auden) unless they are a well-known place or thing.
        caps = word.length > 4 || places.test(word) || !/^\s+[A-Z][a-z]/.test(after);
      } else if (word.length === 1) {
        // A lone I or A in a run of shouted words (“I HATE YOU”), not one that merely precedes an acronym.
        caps = /[A-Z]{2} $/.test(text.slice(0, match.index))
          || (/(?:^|[“"‘(]|[.!?:;,—–] ?)$/.test(text.slice(0, match.index)) && /^ [A-Z’']{2,}[ ,]+[A-Z]{2}/.test(after));
      } else if (/[0-9_]/.test(before)) {
        caps = false;  // a unit after its number (270GW)
      } else if (!ending.test(after)) {
        caps = false;  // JPMorgan, EBay, TWh
      } else if (/[A-Za-z]/.test(before)) {
        caps = true;  // OpenAI
      } else {
        // Numerals: those of I, V and X, and long ones. Short ones with other letters are acronyms (DC, ML, CV).
        caps = !(roman.test(word) && (/^[IVX]+$/.test(word) || word.length > 3) && ending.exec(after)[0] === '');
      }
      if (!caps) continue;
      parts.push(text.slice(done, match.index), word);
      done = match.index + word.length;
    }
    parts.push(text.slice(done));
    return parts;
  }
})();
