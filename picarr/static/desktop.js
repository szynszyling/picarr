// Picarr's desktop window, laid out like MusicBrainz Picard: a file browser, the albums still
// to be matched, the matched albums, and a table of original and new tags for the selection.
// It draws its own screen but uses app.js for data, dialogs and every action.
const Desktop = (() => {
  const wide = matchMedia('(min-width: 1000px) and (min-height: 540px)');
  const active = () => wide.matches && localStorage.getItem('picarr-layout') !== 'phone';

  const albumFiles = new Map();   // album id -> indexed files, in disc and track order
  const albumTags = new Map();    // album id -> {id: {original, draft, revision, edit_revision}}
  const matches = new Map();      // album id -> {file id: tags proposed by a match not yet accepted}
  const open = new Set();         // expanded rows: "l:" library artists and folders, "w:" albums
  let selected = new Set();       // "a:<album>" and "t:<album>:<file>"
  let anchor = null;
  let browser = 'albums';
  let filter = '';
  let library = [], folders = [];
  let running = new Map();
  const editLimit = 200;          // albums whose tags can be edited together
  let foldersRead = null;         // which folder listing is held, as it takes many requests
  let jobTimer, filterTimer, menu = null, editing = null, tagRow = null, drag = null;
  let generation = 0;

  const albumSelection = () => [...new Set([...selected].map(key => key.split(':')[1]))];
  const wholeAlbums = () => [...selected].filter(key => key.startsWith('a:')).map(key => key.slice(2));
  const selectedFiles = () => [...selected].filter(key => key.startsWith('t:')).map(key => key.split(':')[2]);
  const byId = id => workspaceAlbums.find(album => album.id === id);
  const isMatched = album => !album.local_only && ['ready', 'attention', 'accepted', 'queued'].includes(album.state);
  const picardIcon = name => `<img alt="" src="/picard-icons/${name}.png" width="16" height="16">`;
  const time = ms => ms ? Math.floor(ms / 60000) + ':' + String(Math.round(ms / 1000) % 60).padStart(2, '0') : '';
  const first = (values, key) => [].concat(values?.[key] || [])[0] || '';
  const proposedTags = (album, file) => matches.get(album)?.[file] || {};

  // ---------------------------------------------------------------------------- data
  async function loadAlbums(ids) {
    for (let i = 0; i < ids.length; i += 8)
      await Promise.all(ids.slice(i, i + 8).map(id => loadAlbum(id).catch(error => showToast(error.message))));
  }
  const toRead = () => albumSelection().length > editLimit ? [] : albumSelection();

  async function loadAlbum(id) {
    // A match waiting to be accepted is kept apart from the drafts, so it is read as well
    const album = byId(id);
    const waiting = album && !album.local_only && ['ready', 'attention'].includes(album.state);
    const [files, matrix, match] = await Promise.all([
      api('library/files?' + query({album: id, all: '1'})),
      api('edits/inspect', 'POST', {album: id, matrix: true}),
      waiting ? api('album-proposals/' + encodeURIComponent(state.activeWsId) + '/' + id).catch(() => null) : null,
    ]);
    const changes = (match?.data.changes || []).filter(change => Object.keys(change.patch).length);
    if (changes.length) matches.set(id, Object.fromEntries(changes.map(change => [change.id, change.patch])));
    else matches.delete(id);
    albumFiles.set(id, files.items);
    albumTags.set(id, Object.fromEntries(matrix.files.map(file => [file.id, file])));
  }

  async function loadBrowser() {
    if (browser === 'albums') {
      const result = await api('library/albums?' + query({q: filter, all: '1', workspace: state.activeWsId}));
      library = result.items;
      return;
    }
    const listing = filter + '|' + libraryTrackCount;
    if (foldersRead === listing) return;
    const items = [];
    let after = '';
    do {
      const result = await api('library/folders?' + query({q: filter, folder_after: after}));
      items.push(...result.items);
      after = result.after;
    } while (after && items.length < 4000);
    folders = items;
    foldersRead = listing;
  }

  async function refreshWindow(version) {
    const mine = ++generation;
    const [workspaces, access, counts] = await Promise.all([api('workspaces'), api('access'),
      api('library/counts?' + query({workspace: state.activeWsId}))]);
    if (version !== refreshVersion || mine !== generation) return;
    state.workspaces = workspaces.map(w => ({...w, trackIds: []}));
    state.activeWsId = activeWorkspace().id;
    state.draftCount = counts.drafts;
    libraryTrackCount = counts.tracks;
    state.accessMode = access.password_required ? 'password-protected' : 'lan-open';
    await Promise.all([reloadWorkspaceAlbums(), loadBrowser()]);
    // Rows that are gone drop out of the selection; what is on screen is read again
    const present = new Set(workspaceAlbums.map(album => album.id));
    selected = new Set([...selected].filter(key => present.has(key.split(':')[1])));
    const wanted = new Set([...toRead(),
      ...workspaceAlbums.filter(album => open.has('w:' + album.id)).map(album => album.id)]);
    for (const cache of [albumFiles, albumTags, matches])
      for (const id of cache.keys()) if (!wanted.has(id)) cache.delete(id);
    await loadAlbums([...wanted]);
    if (version !== refreshVersion || mine !== generation) return;
    // A redraw would throw away what is being typed
    if (editing) return;
    render();
    if (workspaceAlbums.some(album => album.state === 'queued') && !state.modal)
      pollTimer = setTimeout(() => { if (!state.modal) refresh(); }, 1800);
  }

  // Background work is watched so that the panes follow it without being asked
  async function watchJobs() {
    clearTimeout(jobTimer);
    if (!active()) return;
    try {
      const history = await api('jobs/history?' + query({after: ''}));
      const now = new Map(history.items.filter(job => ['queued', 'running'].includes(job.state))
        .map(job => [job.id, showJob(job)]));
      const finished = [...running.keys()].some(id => !now.has(id));
      running = now;
      const label = document.getElementById('d-jobs');
      if (label) label.textContent = jobSummary();
      if (finished && !state.modal && !editing && ['library', 'workspace'].includes(state.view)) await refresh();
    } catch { /* the next round tries again */ }
    jobTimer = setTimeout(watchJobs, running.size ? 1200 : 4000);
  }

  const jobSummary = () => running.size
    ? [...running.values()].map(job => job.type + (job.progress ? ' · ' + job.progress : '')).join('   |   ')
    : 'Ready';

  // ---------------------------------------------------------------------------- actions
  const need = (list, what = 'Select an album first.') => { if (!list.length) throw new Error(what); return list; };
  const lookupIds = () => albumSelection().filter(id => !byId(id)?.local_only);

  async function addAlbums(ids, lookup = false) {
    if (!ids.length) return;
    // The server takes up to 500 albums at a time
    for (let i = 0; i < ids.length; i += 500) await albumAction('add', ids.slice(i, i + 500));
    selected = new Set(ids.map(id => 'a:' + id));
    if (lookup) return lookupAlbums(ids);
    await refresh();
    showToast('Added ' + plural(ids.length, 'album') + '.');
  }

  async function folderAlbums(path) {
    const inside = folders.filter(item => item.folder === path || item.folder.startsWith(path + '/'));
    const results = await Promise.all(inside.slice(0, 500).map(item =>
      api('library/files?' + query({folder: item.folder, all: '1'}))));
    return [...new Set(results.flatMap(result => result.items.map(file => file.group_id)))].filter(Boolean);
  }

  // What is picked in the file browser
  const picked = new Set();
  async function pickedAlbums() {
    const ids = [];
    for (const key of picked) {
      if (key.startsWith('album:')) ids.push(key.slice(6));
      if (key.startsWith('artist:')) ids.push(...library.filter(a => a.artist === key.slice(7)).map(a => a.id));
      if (key.startsWith('folder:')) ids.push(...await folderAlbums(key.slice(7)));
    }
    return [...new Set(ids)];
  }

  async function addPicked(lookup = false) {
    if (!picked.size) {
      document.getElementById('d-filter')?.focus();
      return showToast('Pick albums or folders in the file browser, then press Add.');
    }
    const ids = await pickedAlbums();
    picked.clear();
    await addAlbums(ids, lookup);
  }

  async function addFromFolder() {
    browser = 'folders';
    picked.clear();
    await loadBrowser();
    render();
    showToast('Pick folders on the left, then press Add.');
  }

  function lookup() { return lookupAlbums(need(lookupIds())); }
  function scan() { openAlbumOperation(need(lookupIds()), 'identify'); }

  function inBrowser() {
    const album = byId(need(albumSelection())[0]);
    const text = [album.artist, album.title].filter(Boolean).join(' ');
    window.open('https://musicbrainz.org/search?' + query({type: 'release', query: text}), '_blank', 'noopener');
  }

  function save() {
    const files = selectedFiles().filter(id => [...albumTags.values()].some(tags => tags[id]?.draft
      && Object.keys(tags[id].draft).length));
    if (files.length && !wholeAlbums().length) return openReview(files);
    openBatchAlbumReview(need(albumSelection()));
  }

  async function info() {
    const files = selectedFiles();
    if (files.length === 1) {
      await openTrackEditor(files[0]);
      state.editorTab = 'info';
      render();
      return loadFileInfo();
    }
    const albums = need(albumSelection());
    const album = byId(albums[0]);
    if (['ready', 'attention', 'accepted'].includes(album.state) && !album.local_only) return openAlbumProposal(album.id);
    return openBulk(album.id);
  }

  async function edit() {
    const files = selectedFiles();
    if (files.length === 1) return openTrackEditor(files[0]);
    return openBulk(need(albumSelection())[0]);
  }

  async function remove() {
    const ids = need(wholeAlbums(), 'Select the albums to remove from the workspace.');
    await albumAction('remove', ids);
    selected.clear();
    await refresh();
    showToast('Removed from the workspace. Files are untouched.');
  }

  function play() {
    const files = selectedFiles();
    if (files.length && !wholeAlbums().length) {
      const all = [...albumFiles.values()].flat();
      return playTracks(files.map(id => ({id, title: all.find(file => file.id === id)?.title || 'Track'})));
    }
    return playAlbums(need(albumSelection()));
  }

  const proposed = () => albumSelection().find(id => !byId(id)?.local_only && ['ready', 'attention', 'accepted'].includes(byId(id)?.state));

  function albumTool(operation) { openAlbumOperation(need(albumSelection()), operation); }

  async function showOptions() {
    state.prefScroll = 0;
    state.modal = 'preferences';
    render();
  }

  async function searchManually() {
    const id = need(albumSelection())[0];
    const album = byId(id);
    await loadAlbum(id);
    state.wsSelected = new Set(albumFiles.get(id).map(file => file.id));
    state.mbQuery = [album.artist, album.title].filter(Boolean).join(' ');
    state.mbEntity = 'releases';
    await navigate('search');
  }

  async function ripLog() {
    const id = need(albumSelection())[0];
    await loadAlbum(id);
    await startMatch({action: 'cdlog', files: albumFiles.get(id).map(file => file.id)});
  }

  function setLayout(layout) {
    localStorage.setItem('picarr-layout', layout);
    closeMenu();
    state.modal = null;
    apply();
  }

  function selectAll() {
    selected = new Set(workspaceAlbums.map(album => 'a:' + album.id));
    selectionChanged();
  }

  // Name, Picard icon, shortcut, action and when it can be used. Browsers keep Ctrl+T for tabs,
  // so Picard's two shortcuts that use it are left out.
  const some = () => selected.size > 0;
  const commands = {
    addFolder: ['Add folder', 'folder', 'Ctrl+E', addFromFolder],
    add: ['Add files', 'document-open', 'Ctrl+O', () => addPicked()],
    rescan: ['Rescan library', 'view-refresh', '', async () => {
      const {job} = await api('scans', 'POST', {});
      running.set(job, {type: 'Library Scan'});
      watchJobs();
    }],
    lookup: ['Lookup', 'picard-auto-tag', 'Ctrl+L', lookup, () => lookupIds().length],
    scan: ['Scan', 'picard-analyze', 'Ctrl+Y', scan, () => lookupIds().length],
    browser: ['Lookup in browser', 'lookup-musicbrainz', 'Ctrl+Shift+L', inBrowser, some],
    search: ['Search for similar albums…', 'lookup-musicbrainz', '', searchManually, some],
    rip: ['Look up from rip log…', 'media-optical', '', ripLog, some],
    save: ['Save', 'document-save', 'Ctrl+S', save, some],
    match: ['Review match…', 'media-optical', '', () => openAlbumProposal(proposed()), () => proposed()],
    addLookup: ['Add and look up', 'picard-auto-tag', '', () => addPicked(true)],
    info: ['Info', 'picard-edit-tags', 'Ctrl+I', info, some],
    edit: ['Edit tags…', 'picard-edit-tags', 'Enter', edit, some],
    remove: ['Remove', 'list-remove', 'Del', remove, () => wholeAlbums().length],
    play: ['Play', 'play-music', 'Ctrl+Shift+P', play, some],
    refresh: ['Refresh metadata', 'view-refresh', 'Ctrl+R', () => albumTool('refresh'), () => lookupIds().length],
    local: ['Manage locally', 'folder', '', () => setAlbumLocalManagement(need(lookupIds()), true), () => lookupIds().length],
    enable: ['Enable lookup', 'picard-auto-tag', '', () => setAlbumLocalManagement(need(albumSelection()), false),
      () => albumSelection().some(id => byId(id)?.local_only)],
    filenames: ['Tags from file names…', 'picard-tags-from-filename', '', () => openFilenames(need(albumSelection())), some],
    scripts: ['Run tagging script…', 'picard-edit-tags', '', () => albumTool('scripts'), some],
    naming: ['Rename files…', 'document-save', '', () => albumTool('naming'), some],
    artist: ['Artist normalisation…', 'picard-edit-tags', '', () => albumTool('artist'), some],
    artwork: ['Find cover art…', 'media-optical', '', () => albumTool('artwork'), () => lookupIds().length],
    upload: ['Upload front cover…', 'document-open', '', () => albumTool('upload'), some],
    audit: ['Check release IDs and covers…', 'view-refresh', '', () => albumTool('audit'), () => lookupIds().length],
    rollback: ['Review rollback…', 'view-refresh', '', () => reviewAlbumRollback(need(albumSelection())), some],
    trash: ['Move files to trash…', 'list-remove', 'Shift+Del', () => askTrashAlbums(need(albumSelection())), some],
    more: ['All album actions…', '', '', () => openAlbumOperation(need(albumSelection())), some],
    selectAll: ['Select all', '', 'Ctrl+A', selectAll],
    options: ['Options…', '', 'Ctrl+Shift+O', showOptions],
    releasePrefs: ['Release preferences…', 'media-optical', '', () => openAlbumPreferences()],
    openTrash: ['Trash…', 'list-remove', '', () => openTrash()],
    workspaceNew: ['New workspace…', '', '', () => { state.modal = 'new-workspace'; render(); }],
    workspaceFiles: ['Import and export workspace…', '', '', () => { state.modal = 'ws-menu'; render(); }],
    tagger: ['Tagger', '', '', () => navigate('workspace')],
    mbSearch: ['Search MusicBrainz', '', '', () => navigate('search')],
    activity: ['Activity and jobs', '', '', () => navigate('activity')],
    status: ['Theme and access…', '', '', () => { state.modal = 'settings'; render(); }],
    phone: ['Use phone layout', '', '', () => setLayout('phone')],
    help: ['Keyboard shortcuts…', '', '', () => { state.modal = 'shortcuts'; render(); }],
    mbSite: ['MusicBrainz Picard manual ↗', '', '', () => window.open('https://picard-docs.musicbrainz.org/', '_blank', 'noopener')],
  };
  const menus = [
    ['File', ['addFolder', 'add', 'rescan', '-', 'workspaceNew', 'workspaceFiles', '-', 'play', 'save', 'openTrash']],
    ['Edit', ['selectAll', 'edit', 'info', '-', 'remove', 'trash']],
    ['View', ['tagger', 'mbSearch', 'activity', '-', 'phone']],
    ['Options', ['options', 'releasePrefs', 'status']],
    ['Tools', ['lookup', 'match', 'scan', 'search', 'browser', 'rip', 'refresh', '-', 'filenames', 'scripts', 'naming',
      'artist', '-', 'artwork', 'upload', 'audit', '-', 'local', 'enable', 'rollback']],
    ['Help', ['help', 'mbSite']],
  ];
  const toolbar = ['addFolder', 'add', '-', 'lookup', 'scan', 'browser', '-', 'save', 'info', 'remove', '-', 'play'];
  const usable = name => { const test = commands[name][4]; return test ? Boolean(test()) : true; };

  async function run(name) {
    closeMenu();
    try { await commands[name][3](); } catch (error) { showToast(error.message); }
  }

  // ---------------------------------------------------------------------------- menus
  function closeMenu() {
    menu?.element.remove();
    menu = null;
    document.querySelector('.d-menubar .open')?.classList.remove('open');
  }

  function showMenu(names, x, y, title = null) {
    closeMenu();
    const element = document.createElement('div');
    element.className = 'd-menu';
    element.setAttribute('role', 'menu');
    element.innerHTML = names.map(name => {
      if (name === '-') return '<hr>';
      const [label, icon, keys] = commands[name];
      return `<button type="button" role="menuitem" data-command="${name}" ${usable(name) ? '' : 'disabled'}>
        <span class="d-menu-icon">${icon ? picardIcon(icon) : ''}</span><span>${esc(label)}</span><kbd>${keys}</kbd></button>`;
    }).join('');
    element.addEventListener('click', event => {
      const button = event.target.closest('[data-command]');
      if (button) run(button.dataset.command);
    });
    document.body.append(element);
    element.style.left = Math.max(4, Math.min(x, innerWidth - element.offsetWidth - 4)) + 'px';
    element.style.top = Math.max(4, Math.min(y, innerHeight - element.offsetHeight - 4)) + 'px';
    menu = {element, title};
  }

  function openBarMenu(button) {
    const box = button.getBoundingClientRect();
    showMenu(menus.find(([title]) => title === button.dataset.menu)[1], box.left, box.bottom, button.dataset.menu);
    button.classList.add('open');
  }

  function contextNames() {
    const tracks = selectedFiles().length && !wholeAlbums().length;
    const albums = albumSelection().map(byId);
    if (tracks) return ['edit', 'info', 'play', '-', 'save'];
    return ['info', 'edit', 'play', '-', ...(proposed() ? ['match'] : []), 'lookup', 'scan', 'search', 'browser', 'refresh',
      albums.some(album => album?.local_only) ? 'enable' : 'local', '-', 'save', 'rollback', 'more', '-', 'remove', 'trash'];
  }

  // ---------------------------------------------------------------------------- panes
  function libraryRows() {
    const present = new Set(workspaceAlbums.map(album => album.id));
    const row = (key, depth, label, detail, extra = '', expander = null) => `
      <div class="d-item${picked.has(key) ? ' selected' : ''}" data-pick="${esc(key)}" draggable="true" style="--depth:${depth}">
        ${expander === null ? '<span class="d-twist"></span>'
          : `<button type="button" class="d-twist" data-toggle="${esc(expander)}" aria-label="Expand">${open.has(expander) ? '▾' : '▸'}</button>`}
        ${extra}<span class="d-name">${esc(label)}</span><span class="d-detail">${esc(detail)}</span>
      </div>`;
    if (browser === 'albums') {
      if (!library.length) return `<p class="d-empty">${filter ? 'No albums match.' : 'The library is empty. Press File → Rescan library.'}</p>`;
      const artists = new Map();
      for (const album of library) {
        if (!artists.has(album.artist)) artists.set(album.artist, []);
        artists.get(album.artist).push(album);
      }
      return [...artists].sort(([a], [b]) => a.localeCompare(b)).map(([artist, albums]) => {
        const key = 'l:' + artist, expanded = filter || open.has(key);
        return row('artist:' + artist, 0, artist || 'Unknown artist', albums.length, '', key)
          + (expanded ? albums.map(album => row('album:' + album.id, 1, album.title || 'Unknown album',
            present.has(album.id) ? '✓' : album.count, picardIcon('media-optical'))).join('') : '');
      }).join('');
    }
    if (!folders.length) return `<p class="d-empty">${filter ? 'No folders match.' : 'No folders yet.'}</p>`;
    // Build a tree from the folder paths
    const root = {children: new Map(), count: 0};
    for (const {folder, count} of folders) {
      let node = root;
      for (const part of folder.split('/').filter(Boolean)) {
        if (!node.children.has(part)) node.children.set(part, {children: new Map(), count: 0});
        node = node.children.get(part);
        node.count += count;
      }
    }
    const walk = (node, path, depth) => [...node.children].sort(([a], [b]) => a.localeCompare(b, undefined, {numeric: true}))
      .map(([name, child]) => {
        const full = path ? path + '/' + name : name, key = 'l:/' + full;
        return row('folder:' + full, depth, name, child.count, picardIcon('folder'), child.children.size ? key : null)
          + (child.children.size && (filter || open.has(key)) ? walk(child, full, depth + 1) : '');
      }).join('');
    return walk(root, '', 0);
  }

  // Picard's little status pictures, in front of each album and track
  function albumMark(album) {
    if (album.state === 'queued') return '<span class="d-spin" title="Looking up"></span>';
    if (album.state === 'attention' && !album.local_only) return '<span class="d-mark warn" title="Needs attention">!</span>';
    if (album.unsaved) return '<span class="d-mark bad" title="Not saved">×</span>';
    if (album.drafts || album.state === 'ready') return '<span class="d-mark changed" title="Has changes to save">●</span>';
    if (album.state === 'accepted') return '<span class="d-mark good" title="Matched and saved">✓</span>';
    return picardIcon('media-optical');
  }

  function trackRows(album) {
    const files = albumFiles.get(album.id);
    if (!files) return '<div class="d-row d-track"><span></span><span class="d-detail">Loading…</span></div>';
    const tags = albumTags.get(album.id) || {};
    const discs = files.some(file => file.disc > 1);
    return files.map(file => {
      const draft = {...tags[file.id]?.draft, ...proposedTags(album.id, file.id)};
      const value = (key, fallback) => key in draft ? first(draft, key) : fallback;
      const changed = Object.keys(draft).length || file.dirty;
      const number = value('tracknumber', file.track || '');
      const key = 't:' + album.id + ':' + file.id;
      return `<div class="d-row d-track${selected.has(key) ? ' selected' : ''}" data-key="${key}" draggable="true">
        <span class="d-title"><span class="d-twist"></span>
          ${file.state !== 'available' || file.root_state === 'offline' ? '<span class="d-mark bad" title="Unavailable">×</span>'
            : changed ? '<span class="d-mark changed" title="Has changes to save">●</span>' : picardIcon('track-audio')}
          <span class="d-number">${esc((discs && file.disc ? file.disc + '-' : '') + number)}</span>
          <span class="d-name">${esc(value('title', file.title || file.path.split('/').pop()))}</span></span>
        <span class="d-name">${esc(value('artist', file.artist))}</span>
        <span class="d-time">${time(file.duration)}</span>
      </div>`;
    }).join('');
  }

  function albumRows(albums) {
    return albums.map(album => {
      const key = 'a:' + album.id, expanded = open.has('w:' + album.id);
      const files = albumFiles.get(album.id);
      const note = [album.local_only ? 'local' : '', album.drafts ? plural(album.drafts, 'change') : '',
        album.unsaved ? album.unsaved + ' not saved' : ''].filter(Boolean).join(' · ');
      return `<div class="d-row d-album${selected.has(key) ? ' selected' : ''}" data-key="${key}" draggable="true" aria-expanded="${expanded}">
        <span class="d-title"><button type="button" class="d-twist" data-toggle="w:${album.id}" aria-label="Show tracks of ${esc(album.title)}">${expanded ? '▾' : '▸'}</button>
          ${albumMark(album)}<span class="d-name">${esc(album.title || 'Unknown album')}</span>
          <span class="d-detail">${album.count}${note ? ' · ' + esc(note) : ''}</span></span>
        <span class="d-name">${esc(album.artist || 'Unknown artist')}</span>
        <span class="d-time">${files ? time(files.reduce((sum, file) => sum + (file.duration || 0), 0)) : ''}</span>
      </div>${expanded ? trackRows(album) : ''}`;
    }).join('');
  }

  function pane(name, title, albums, empty) {
    return `<section class="d-pane d-${name}" data-drop="${name}" aria-label="${title}">
      <div class="d-head"><span>${title}<em>${albums.length}</em></span><span>Artist</span><span class="d-time">Length</span></div>
      <div class="d-list overflow-y-auto" tabindex="0" role="listbox" aria-multiselectable="true">
        ${albums.length ? albumRows(albums) : `<p class="d-empty">${empty}</p>`}
      </div>
    </section>`;
  }

  // ---------------------------------------------------------------------------- tag table
  const tagOrder = ['title', 'artist', 'album', 'albumartist', 'tracknumber', 'totaltracks', 'discnumber',
    'totaldiscs', 'date', 'originaldate', 'genre'];

  function tagTargets() {
    const targets = new Map();
    // Never part of a selection: an edit must reach everything that is highlighted
    if (albumSelection().length > editLimit || albumSelection().some(id => !albumTags.has(id))) return [];
    for (const key of selected) {
      const [type, album, file] = key.split(':');
      const tags = albumTags.get(album);
      if (!tags) continue;
      const add = item => targets.set(item.id, {...item, album, proposed: proposedTags(album, item.id)});
      if (type === 'a') Object.values(tags).forEach(add);
      else if (tags[file]) add(tags[file]);
    }
    return [...targets.values()];
  }

  function tagSummary(files) {
    const keys = new Set(files.flatMap(file => [file.original, file.draft, file.proposed].flatMap(Object.keys)));
    const order = key => { const at = tagOrder.indexOf(key); return at < 0 ? tagOrder.length : at; };
    const text = values => (values == null ? [] : [].concat(values)).join('\n');
    return [...keys].filter(key => !key.startsWith('~')).sort((a, b) => order(a) - order(b) || a.localeCompare(b)).map(key => {
      const before = files.map(file => text(file.original[key]));
      const after = files.map(file => text({...file.original, ...file.draft, ...file.proposed}[key]));
      const show = values => new Set(values).size === 1 ? {value: values[0]}
        : {value: '', varies: new Set(values).size};
      const changed = before.some((value, i) => value !== after[i]);
      const state = !changed ? '' : after.every(value => !value) ? 'removed'
        : before.every(value => !value) ? 'added' : 'changed';
      return {key, original: show(before), next: show(after), state};
    });
  }

  function tagTable() {
    const files = tagTargets();
    if (albumSelection().length > editLimit)
      return `<p class="d-empty">Select ${editLimit} albums or fewer to see and edit tags.</p>`;
    if (!files.length) {
      const waiting = albumSelection().some(id => !albumTags.has(id));
      return `<p class="d-empty">${waiting ? 'Reading tags…' : 'Select an album or track to see its tags.'}</p>`;
    }
    const value = item => item.varies ? `<i>(${item.varies} different values across ${files.length} tracks)</i>`
      : esc(item.value).replaceAll('\n', '<br>') || '';
    const rows = tagSummary(files).map(row => `<tr data-tag="${esc(row.key)}" class="${row.state}${tagRow === row.key ? ' selected' : ''}">
      <th scope="row">${esc(row.key)}</th><td>${value(row.original)}</td>
      <td class="d-new" title="Double-click to edit">${value(row.next)}</td></tr>`).join('');
    return `<table class="d-tags">
      <thead><tr><th scope="col">Tag <small>${plural(files.length, 'track')}</small></th><th scope="col">Original value</th><th scope="col">New value${files.some(file => Object.keys(file.proposed).length) ? ' <small>match not yet accepted</small>' : ''}</th></tr></thead>
      <tbody>${rows}<tr class="d-add"><th scope="row" colspan="3"><button type="button" data-add>+ Add new tag…</button></th></tr></tbody>
    </table>`;
  }

  // An edit made on top of a waiting match would invalidate it, so the match is drafted first
  async function acceptMatches(files) {
    const ids = [...new Set(files.map(file => file.album))].filter(id => matches.has(id));
    if (!ids.length) return;
    if (ids.some(id => byId(id)?.state !== 'ready'))
      throw new Error('This match needs attention. Right-click the album and choose Review match first.');
    await albumAction('accept', ids);
    await reloadWorkspaceAlbums();
    await loadAlbums(ids);
    if (ids.some(id => byId(id)?.state !== 'accepted')) throw new Error('The match could not be accepted. Review it first.');
    showToast('Match accepted, so your edit is drafted on top of it.');
  }

  // Draft a tag for everything selected. Nothing is written until it is saved.
  async function setTag(key, values, files = tagTargets()) {
    await acceptMatches(files);
    // Revisions are read now, as accepting a match changes them
    const entries = files.map(file => albumTags.get(file.album)[file.id])
      .map(({id, revision, edit_revision}) => ({id, revision, edit_revision}));
    const failed = [];
    for (let i = 0; i < entries.length; i += 100) {
      const result = await api('edits/batch', 'POST', {files: entries.slice(i, i + 100), patch: {[key]: values}});
      failed.push(...result.items.filter(item => !item.saved));
    }
    await refresh();
    if (failed.length) showToast(failed[0].message);
  }

  async function revertTag(key) {
    // Setting a tag to its original value takes it out of the draft
    const groups = new Map();
    const targets = tagTargets().filter(file => key in file.draft || key in file.proposed);
    await acceptMatches(targets);
    for (const file of targets) {
      const original = file.original[key] == null ? null : [].concat(file.original[key]);
      const group = JSON.stringify(original);
      if (!groups.has(group)) groups.set(group, {original, files: []});
      groups.get(group).files.push(file);
    }
    for (const {original, files} of groups.values()) await setTag(key, original, files);
  }

  function editCell(key, cell) {
    if (editing) return;
    const row = tagSummary(tagTargets()).find(item => item.key === key);
    const input = document.createElement('textarea');
    input.value = row?.next.varies ? '' : row?.next.value || '';
    input.placeholder = row?.next.varies ? 'Replaces the different values' : 'One value per line';
    input.rows = Math.max(1, input.value.split('\n').length);
    input.setAttribute('aria-label', 'New value for ' + key);
    cell.replaceChildren(input);
    const before = input.value;
    const finish = async keep => {
      if (!editing) return;
      editing = null;
      if (keep && input.value !== before) {
        const values = lines(input.value);
        try { await setTag(key, values.length ? values : null); } catch (error) { showToast(error.message); }
      }
      updatePanels();
    };
    editing = {finish};
    input.addEventListener('keydown', event => {
      event.stopPropagation();
      if (event.key === 'Escape') { event.preventDefault(); finish(false); }
      else if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); finish(true); }
    });
    input.addEventListener('blur', () => finish(true));
    input.focus();
    input.select();
  }

  function addNewTag(button) {
    const input = document.createElement('input');
    input.placeholder = 'Tag name, then Enter';
    input.setAttribute('aria-label', 'New tag name');
    button.replaceWith(input);
    editing = {};
    const cancel = () => { editing = null; updatePanels(); };
    input.addEventListener('keydown', event => {
      event.stopPropagation();
      if (event.key === 'Escape') cancel();
      if (event.key !== 'Enter') return;
      const key = input.value.trim().toLowerCase();
      if (!key) return cancel();
      editing = null;
      const cell = input.closest('tr');
      cell.innerHTML = `<th scope="row">${esc(key)}</th><td></td><td class="d-new"></td>`;
      editCell(key, cell.lastElementChild);
    });
    input.addEventListener('blur', () => { if (input.isConnected && editing && !editing.finish) cancel(); });
    input.focus();
  }

  function tagMenu(key, x, y) {
    closeMenu();
    const element = document.createElement('div');
    element.className = 'd-menu';
    element.setAttribute('role', 'menu');
    const drafted = tagTargets().some(file => key in file.draft || key in file.proposed);
    element.innerHTML = `<button type="button" role="menuitem" data-tag-action="edit"><span class="d-menu-icon"></span><span>Edit value</span></button>
      <button type="button" role="menuitem" data-tag-action="revert" ${drafted ? '' : 'disabled'}><span class="d-menu-icon"></span><span>Use original value</span></button>
      <button type="button" role="menuitem" data-tag-action="remove"><span class="d-menu-icon"></span><span>Remove tag</span></button>`;
    element.addEventListener('click', async event => {
      const action = event.target.closest('[data-tag-action]')?.dataset.tagAction;
      if (!action) return;
      closeMenu();
      if (action === 'edit') return editCell(key, document.querySelector(`.d-tags tr[data-tag="${CSS.escape(key)}"] .d-new`));
      try { await (action === 'revert' ? revertTag(key) : setTag(key, null)); } catch (error) { showToast(error.message); }
    });
    document.body.append(element);
    element.style.left = Math.min(x, innerWidth - element.offsetWidth - 4) + 'px';
    element.style.top = Math.min(y, innerHeight - element.offsetHeight - 4) + 'px';
    menu = {element, title: null};
  }

  function coverBox() {
    const album = byId(albumSelection()[0]);
    const art = album?.art;
    return `<div class="d-cover">
      ${art && /^[a-f0-9]{64}$/.test(art) ? `<a href="/api/v1/artwork/${art}" target="_blank" rel="noopener"><img alt="Front cover of ${esc(album.title)}" src="/api/v1/artwork/${art}"></a>`
        : `<div class="d-nocover"><img alt="" src="/picard-icons/image-missing.png" width="48" height="48"><span>${album ? 'No cover art' : ''}</span></div>`}
      ${album ? `<div class="d-cover-actions">
        <button type="button" data-command="artwork" ${usable('artwork') ? '' : 'disabled'}>Find…</button>
        <button type="button" data-command="upload">Upload…</button></div>` : ''}
    </div>`;
  }

  const statusLine = () => [plural(libraryTrackCount, 'file') + ' in library',
    plural(workspaceAlbums.length, 'album') + ' in workspace',
    selected.size ? albumSelection().length + ' selected' : '',
    state.draftCount ? plural(state.draftCount, 'unsaved change') : ''].filter(Boolean).join(' · ');

  // ---------------------------------------------------------------------------- screen
  function view() {
    const main = !['search', 'activity'].includes(state.view);
    const unmatched = workspaceAlbums.filter(album => !isMatched(album));
    const matched = workspaceAlbums.filter(isMatched);
    const sizes = JSON.parse(localStorage.getItem('picarr-desktop-sizes') || '{}');
    const style = Object.entries(sizes).map(([key, value]) => `--${key}:${Number(value)}px`).join(';');
    const down = ['offline', 'unreachable'].includes(state.connection);
    return `
      <header class="d-top">
        <div class="d-menubar" role="menubar">
          <img alt="" src="/icon.svg" width="22" height="22"><strong>Picarr</strong>
          ${menus.map(([title]) => `<button type="button" role="menuitem" data-menu="${title}">${title}</button>`).join('')}
          <span class="d-space"></span>
          <select aria-label="Workspace" ${listen('change', async function() { selected.clear(); await setWorkspace(this.value); })}>
            ${state.workspaces.map(w => `<option value="${esc(w.id)}" ${w.id === state.activeWsId ? 'selected' : ''}>${esc(w.name)}</option>`).join('')}
          </select>
        </div>
        <div class="d-toolbar" role="toolbar">
          ${toolbar.map(name => name === '-' ? '<span class="d-sep"></span>' : `<button type="button" data-command="${name}" title="${commands[name][0]}${commands[name][2] ? ' (' + commands[name][2] + ')' : ''}" ${usable(name) ? '' : 'disabled'}>
            <img alt="" src="/picard-icons/${commands[name][1]}.png" width="22" height="22"><span>${commands[name][0] === 'Lookup in browser' ? 'In browser' : commands[name][0]}</span></button>`).join('')}
          <span class="d-space"></span>
          ${['tagger', 'mbSearch', 'activity'].map(name => {
            const current = name === 'tagger' ? main : state.view === (name === 'mbSearch' ? 'search' : 'activity');
            return `<button type="button" class="d-view" data-command="${name}" aria-pressed="${current}">${{tagger: 'Tagger', mbSearch: 'Search', activity: 'Activity'}[name]}</button>`;
          }).join('')}
        </div>
      </header>
      <main class="d-main" style="${style}">
        ${main ? `
          <div class="d-panes">
            <section class="d-pane d-library" aria-label="File browser">
              <div class="d-browser-head">
                <div class="d-switch">
                  ${['albums', 'folders'].map(name => `<button type="button" data-browser="${name}" aria-pressed="${browser === name}">${name === 'albums' ? 'Albums' : 'Folders'}</button>`).join('')}
                </div>
                <input id="d-filter" type="search" placeholder="Filter library" aria-label="Filter library" value="${esc(filter)}">
              </div>
              <div class="d-list overflow-y-auto" tabindex="0">${libraryRows()}</div>
              <div class="d-browser-foot"><button type="button" data-command="add">Add to workspace</button></div>
            </section>
            <div class="d-split" data-split="library"></div>
            ${pane('unmatched', 'Unmatched', unmatched, 'Double-click an album in the file browser, or drag it here.')}
            <div class="d-split" data-split="unmatched"></div>
            ${pane('matched', 'Albums', matched, 'Select an unmatched album and press Lookup, or drag it here.')}
          </div>
          <div class="d-split across" data-split="bottom"></div>
          <div class="d-bottom">
            <div class="d-meta overflow-y-auto">${tagTable()}</div>
            ${coverBox()}
          </div>` : `<div class="d-view-body">${state.view === 'search' ? renderSearch() : renderActivity()}</div>`}
      </main>
      <footer class="d-status">
        <span class="d-dot ${down ? 'bad' : ''}"></span>${down ? 'Disconnected' : ''}
        <span id="d-counts">${statusLine()}</span><span class="d-space"></span>
        <button type="button" data-command="activity"><span id="d-jobs">${esc(jobSummary())}</span></button>
      </footer>`;
  }

  function renderWindow() {
    closeMenu();
    editing = null;
    listeners = [];
    const app = document.getElementById('app');
    app.innerHTML = `${view()}<div id="toast-layer">${renderToasts()}</div>${state.modal === 'shortcuts' ? shortcutsSheet() : renderModal()}`;
    bindHandlers(app);
    if (state.modal === 'album-operation') {
      for (const section of app.querySelectorAll(':scope > header, :scope > main, :scope > footer')) section.inert = true;
      app.querySelector('.album-action-list button, .album-popup-icon-button')?.focus({preventScroll: true});
    }
  }

  function shortcutsSheet() {
    const rows = Object.values(commands).filter(([, , keys]) => keys)
      .concat([['Move through the list', '', '↑ ↓'], ['Open or close an album', '', '← →'], ['Add to the selection', '', 'Ctrl+click']]);
    return `<div class="sheet-overlay z-40" ${listen('click', async function(event) { if (event.target === this) await closeModal(); })}>
      <div class="sheet bg-white dark:bg-slate-900 shadow-2xl" role="dialog" aria-modal="true">
        <div class="sheet-header"><h2>Keyboard shortcuts</h2><button type="button" class="sheet-dismiss" aria-label="Close" ${listen('click', closeModal)}>${icons.x}</button></div>
        <div class="sheet-body overflow-y-auto"><dl class="d-keys">${rows.map(([label, , keys]) => `<dt><kbd>${keys}</kbd></dt><dd>${esc(label)}</dd>`).join('')}</dl></div>
      </div></div>`;
  }

  // Selecting redraws only what depends on it, so that double-clicks and scrolling are undisturbed
  function updatePanels() {
    const meta = document.querySelector('#app .d-meta');
    if (!meta) return;
    for (const row of document.querySelectorAll('#app [data-key]')) row.classList.toggle('selected', selected.has(row.dataset.key));
    for (const row of document.querySelectorAll('#app [data-pick]')) row.classList.toggle('selected', picked.has(row.dataset.pick));
    for (const button of document.querySelectorAll('#app .d-toolbar [data-command]:not(.d-view)')) button.disabled = !usable(button.dataset.command);
    const top = meta.scrollTop;
    meta.innerHTML = tagTable();
    meta.scrollTop = top;
    document.querySelector('#app .d-cover').outerHTML = coverBox();
    document.getElementById('d-counts').textContent = statusLine();
  }

  async function selectionChanged() {
    updatePanels();
    const missing = toRead().filter(id => !albumTags.has(id));
    if (!missing.length) return;
    await loadAlbums(missing);
    updatePanels();
  }

  const rowKeys = () => [...document.querySelectorAll('#app [data-key]')].map(row => row.dataset.key);

  function select(key, {toggle = false, range = false} = {}) {
    const keys = rowKeys();
    if (range && anchor && keys.includes(anchor)) {
      const [a, b] = [keys.indexOf(anchor), keys.indexOf(key)].sort((x, y) => x - y);
      selected = new Set([...(toggle ? selected : []), ...keys.slice(a, b + 1)]);
    } else if (toggle) {
      if (!selected.delete(key)) selected.add(key);
      anchor = key;
    } else {
      selected = new Set([key]);
      anchor = key;
    }
    selectionChanged();
  }

  async function toggle(key) {
    if (!open.delete(key)) open.add(key);
    if (key.startsWith('w:') && open.has(key) && !albumFiles.has(key.slice(2))) {
      render();
      await loadAlbum(key.slice(2));
    }
    render();
  }

  // ---------------------------------------------------------------------------- events
  const inside = target => active() && target.closest?.('#app');
  const typing = target => target.matches?.('input, textarea, select, [contenteditable]');

  document.addEventListener('click', event => {
    if (!active()) return;
    const barButton = event.target.closest('.d-menubar [data-menu]');
    if (barButton) return menu?.title === barButton.dataset.menu ? closeMenu() : openBarMenu(barButton);
    if (menu && !event.target.closest('.d-menu')) closeMenu();
    if (!inside(event.target) || event.target.closest('.sheet-overlay, .album-actions-overlay')) return;
    const command = event.target.closest('[data-command]');
    if (command) return run(command.dataset.command);
    const twist = event.target.closest('[data-toggle]');
    if (twist) return toggle(twist.dataset.toggle).catch(error => showToast(error.message));
    const source = event.target.closest('[data-browser]');
    if (source) {
      browser = source.dataset.browser;
      picked.clear();
      return loadBrowser().then(render).catch(error => showToast(error.message));
    }
    const pick = event.target.closest('[data-pick]');
    if (pick) {
      const key = pick.dataset.pick;
      if (event.ctrlKey || event.metaKey) { if (!picked.delete(key)) picked.add(key); }
      else { picked.clear(); picked.add(key); }
      return updatePanels();
    }
    const row = event.target.closest('[data-key]');
    if (row) return select(row.dataset.key, {toggle: event.ctrlKey || event.metaKey, range: event.shiftKey});
    const add = event.target.closest('[data-add]');
    if (add) return addNewTag(add);
    const tag = event.target.closest('.d-tags tr[data-tag]');
    if (tag) {
      tagRow = tag.dataset.tag;
      document.querySelectorAll('.d-tags tr').forEach(other => other.classList.toggle('selected', other === tag));
    }
  });

  document.addEventListener('mouseover', event => {
    const button = active() && menu?.title && event.target.closest?.('.d-menubar [data-menu]');
    if (button && button.dataset.menu !== menu.title) openBarMenu(button);
  });

  document.addEventListener('dblclick', event => {
    if (!inside(event.target) || event.target.closest('.sheet-overlay, .album-actions-overlay, [data-toggle]')) return;
    const pick = event.target.closest('[data-pick]');
    if (pick) {
      picked.clear();
      picked.add(pick.dataset.pick);
      return addPicked().catch(error => showToast(error.message));
    }
    const row = event.target.closest('[data-key]');
    if (row) {
      const [type, album, file] = row.dataset.key.split(':');
      if (type === 't') return openTrackEditor(file).catch(error => showToast(error.message));
      return toggle('w:' + album).catch(error => showToast(error.message));
    }
    const cell = event.target.closest('.d-tags .d-new');
    if (cell) editCell(cell.parentElement.dataset.tag, cell);
  });

  document.addEventListener('contextmenu', event => {
    if (!inside(event.target) || typing(event.target) || event.target.closest('.sheet-overlay, .album-actions-overlay')) return;
    const row = event.target.closest('[data-key]');
    const tag = event.target.closest('.d-tags tr[data-tag]');
    const pick = event.target.closest('[data-pick]');
    if (!row && !tag && !pick) return;
    event.preventDefault();
    if (pick) {
      if (!picked.has(pick.dataset.pick)) { picked.clear(); picked.add(pick.dataset.pick); updatePanels(); }
      return showMenu(['add', 'addLookup'], event.clientX, event.clientY);
    }
    if (tag) return tagMenu(tag.dataset.tag, event.clientX, event.clientY);
    if (!selected.has(row.dataset.key)) select(row.dataset.key);
    showMenu(contextNames(), event.clientX, event.clientY);
  });

  function moveSelection(step, extend) {
    const keys = rowKeys();
    if (!keys.length) return;
    const chosen = keys.filter(key => selected.has(key));
    const from = chosen.length ? keys.indexOf(step > 0 ? chosen.at(-1) : chosen[0]) : -1;
    const key = keys[Math.max(0, Math.min(keys.length - 1, from + step))];
    if (extend) selected.add(key);
    else selected = new Set([key]);
    anchor = key;
    selectionChanged();
    document.querySelector(`#app [data-key="${key}"]`)?.scrollIntoView({block: 'nearest'});
  }

  document.addEventListener('keydown', event => {
    if (!active()) return;
    if (event.key === 'Escape') {
      if (menu) return closeMenu();
      if (state.modal) { event.preventDefault(); return closeSheet(); }
      return;
    }
    if (state.modal || typing(event.target) || !['library', 'workspace'].includes(state.view)) return;
    const mod = event.ctrlKey || event.metaKey;
    const combo = (mod ? 'Ctrl+' : '') + (event.shiftKey ? 'Shift+' : '')
      + (event.key === 'Delete' ? 'Del' : event.key.length === 1 ? event.key.toUpperCase() : event.key);
    // Reloading the page keeps working when there is nothing to refresh
    if (combo === 'Ctrl+R' && !usable('refresh')) return;
    const name = Object.keys(commands).find(key => commands[key][2] === combo);
    if (name && (combo !== 'Enter' || !event.target.closest('button'))) {
      event.preventDefault();
      if (usable(name)) run(name);
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      moveSelection(event.key === 'ArrowDown' ? 1 : -1, event.shiftKey);
    }
    if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') {
      const albums = wholeAlbums().filter(id => open.has('w:' + id) !== (event.key === 'ArrowRight'));
      if (!albums.length) return;
      event.preventDefault();
      albums.forEach(id => toggle('w:' + id).catch(error => showToast(error.message)));
    }
  });

  document.addEventListener('input', event => {
    if (!active() || event.target.id !== 'd-filter') return;
    filter = event.target.value;
    clearTimeout(filterTimer);
    filterTimer = setTimeout(async () => {
      try {
        await loadBrowser();
        const list = document.querySelector('#app .d-library .d-list');
        if (list) list.innerHTML = libraryRows();
      } catch (error) { showToast(error.message); }
    }, 250);
  });

  // Drag from the browser to add; drag onto the Albums pane to look up, as in Picard
  document.addEventListener('dragstart', event => {
    if (!inside(event.target)) return;
    const pick = event.target.closest('[data-pick]');
    const row = event.target.closest('[data-key]');
    if (!pick && !row) return;
    if (pick) {
      if (!picked.has(pick.dataset.pick)) { picked.clear(); picked.add(pick.dataset.pick); updatePanels(); }
      drag = {from: 'library'};
    } else {
      if (!selected.has(row.dataset.key)) select(row.dataset.key);
      drag = {from: 'workspace'};
    }
    event.dataTransfer.setData('text/plain', 'picarr');
    event.dataTransfer.effectAllowed = 'copyMove';
  });
  const dropTarget = event => {
    const pane = drag && event.target.closest?.('[data-drop="unmatched"], [data-drop="matched"]');
    return pane && (drag.from === 'library' || pane.dataset.drop === 'matched') ? pane : null;
  };
  document.addEventListener('dragover', event => {
    const pane = dropTarget(event);
    document.querySelectorAll('.d-drop').forEach(other => other !== pane && other.classList.remove('d-drop'));
    if (!pane) return;
    event.preventDefault();
    pane.classList.add('d-drop');
  });
  document.addEventListener('drop', async event => {
    const pane = dropTarget(event);
    if (!pane) return;
    event.preventDefault();
    const lookUp = pane.dataset.drop === 'matched';
    try {
      if (drag.from === 'library') await addPicked(lookUp);
      else await lookup();
    } catch (error) { showToast(error.message); }
    drag = null;
  });
  document.addEventListener('dragend', () => {
    drag = null;
    document.querySelectorAll('.d-drop').forEach(pane => pane.classList.remove('d-drop'));
  });

  // Panes are resized by dragging the lines between them
  document.addEventListener('pointerdown', event => {
    const split = active() && event.target.closest?.('[data-split]');
    if (!split) return;
    event.preventDefault();
    const name = split.dataset.split;
    const main = split.closest('.d-main');
    const target = name === 'bottom' ? main.querySelector('.d-bottom') : split.previousElementSibling;
    const start = name === 'bottom' ? event.clientY : event.clientX;
    const size = name === 'bottom' ? target.offsetHeight : target.offsetWidth;
    let value = size;
    const move = moved => {
      const delta = (name === 'bottom' ? start - moved.clientY : moved.clientX - start);
      const limit = name === 'bottom' ? main.offsetHeight - 160 : main.offsetWidth * .5;
      value = Math.round(Math.max(name === 'bottom' ? 90 : 180, Math.min(limit, size + delta)));
      main.style.setProperty('--' + name, value + 'px');
    };
    const up = () => {
      removeEventListener('pointermove', move);
      removeEventListener('pointerup', up);
      const sizes = JSON.parse(localStorage.getItem('picarr-desktop-sizes') || '{}');
      localStorage.setItem('picarr-desktop-sizes', JSON.stringify({...sizes, [name]: value}));
    };
    addEventListener('pointermove', move);
    addEventListener('pointerup', up);
  });

  // ---------------------------------------------------------------------------- switching
  function apply() {
    const desktop = active();
    document.documentElement.classList.toggle('desktop', desktop);
    closeMenu();
    // The desktop window is the workspace; the phone library tab has no separate place in it
    if (desktop && state.view === 'library') { state.view = 'workspace'; state.libScope = null; }
    clearTimeout(jobTimer);
    render();
    refresh();
    if (desktop) watchJobs();
  }

  return {active, wide, apply, setLayout, render: renderWindow, refresh: refreshWindow};
})();
