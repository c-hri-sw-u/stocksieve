// 本机数据存储。两种存放位置：
// - 浏览器里（默认）：优先用 OPFS（浏览器给网站的私有文件夹），不支持时退回 IndexedDB
// - 用户选的电脑上的文件夹（File System Access API，只有 Chrome / Edge 等支持）：数据是普通文件，
//   清理软件、「清除浏览数据」一般不会动它；浏览器那边丢了记录时，重新选同一个文件夹就能接着用（按 sha256 认回已有文件）
// 用哪种、文件夹是哪个，记在 IndexedDB「xg-settings」里（文件夹的授权句柄只能存在那里）。
// 页面主线程和计算 worker 都用这同一份代码（worker 里用 importScripts 加载）；worker 只读，写都在主线程。
(function (g) {
  const DIR = "xg-data";
  const SUBDIR = "stocksieve-data";  // 用户选的文件夹里再建一个子文件夹放数据，不和别的文件混在一起
  let opfs = null;

  async function opfsDir() {
    if (opfs !== null) return opfs;
    try {
      const root = await navigator.storage.getDirectory();
      opfs = await root.getDirectoryHandle(DIR, { create: true });
    } catch (e) { opfs = false; }
    return opfs;
  }

  // ---- IndexedDB：浏览器里存数据的退路 + 设置
  const dbs = {};
  function db(name, store) {
    if (!dbs[name]) dbs[name] = new Promise((res, rej) => {
      const r = indexedDB.open(name, 1);
      r.onupgradeneeded = () => r.result.createObjectStore(store);
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
    return dbs[name];
  }
  async function idb(name, store, mode, fn) {
    const d = await db(name, store);
    return new Promise((res, rej) => {
      const tx = d.transaction(store, mode);
      const req = fn(tx.objectStore(store));
      tx.oncomplete = () => res(req && req.result);
      tx.onerror = () => rej(tx.error);
    });
  }
  const files = (mode, fn) => idb("xg-data", "files", mode, fn);
  const setting = (k) => idb("xg-settings", "kv", "readonly", (s) => s.get(k)).catch(() => undefined);
  const setSetting = (k, v) => idb("xg-settings", "kv", "readwrite", (s) => (v === undefined ? s.delete(k) : s.put(v, k)));

  // ---- 两种存放位置，接口一样：get / put / del / list
  const browser = {
    kind: "browser",
    async label() { return (await opfsDir()) ? "OPFS" : "IndexedDB"; },
    async put(name, buf) {
      const d = await opfsDir();
      if (d) {
        const w = await (await d.getFileHandle(name, { create: true })).createWritable();
        await w.write(buf); await w.close();
        return;
      }
      await files("readwrite", (s) => s.put(new Blob([buf]), name));
    },
    async get(name) {
      const d = await opfsDir();
      if (d) { try { return await (await (await d.getFileHandle(name)).getFile()).arrayBuffer(); } catch (e) { return null; } }
      const b = await files("readonly", (s) => s.get(name));
      return b ? await b.arrayBuffer() : null;
    },
    async del(name) {
      const d = await opfsDir();
      if (d) { try { await d.removeEntry(name); } catch (e) {} return; }
      await files("readwrite", (s) => s.delete(name));
    },
    async list() {
      const d = await opfsDir();
      if (d) { const out = []; for await (const k of d.keys()) out.push(k); return out; }
      return (await files("readonly", (s) => s.getAllKeys())) || [];
    },
  };

  function folderStore(dir, name) {
    // 没有授权时不能假装「文件不在」（那样页面会以为数据被清掉了），直接报错，让页面请用户点「允许」
    const denied = (e) => {
      if (e && (e.name === "NotAllowedError" || e.name === "SecurityError")) {
        const err = new Error("需要允许访问存数据的文件夹"); err.kind = "folder-permission"; throw err;
      }
    };
    return {
      kind: "folder", dir,
      async label() { return name || dir.name; },
      async put(name, buf) {
        const tmp = await dir.getFileHandle(name, { create: true });
        const w = await tmp.createWritable();
        await w.write(buf); await w.close();
      },
      async get(name) {
        try { return await (await (await dir.getFileHandle(name)).getFile()).arrayBuffer(); }
        catch (e) { denied(e); return null; }
      },
      async del(name) { try { await dir.removeEntry(name); } catch (e) { denied(e); } },
      async list() { const out = []; try { for await (const k of dir.keys()) out.push(k); } catch (e) { denied(e); } return out; },
    };
  }

  // 每次都重新读设置（很快）：页面切换了存放位置，worker 也马上跟着变
  async function current() {
    if ((await setting("mode")) === "folder") {
      const dir = await setting("dir");
      if (dir) return folderStore(dir, await setting("label"));
    }
    return browser;
  }
  const isData = (n) => /\.(parquet|json)$/.test(n);

  g.XGStore = {
    // 这个浏览器能不能把数据存到电脑上的文件夹（只在页面主线程里有意义）
    folderSupported: typeof g.showDirectoryPicker === "function",
    async kind() { return (await current()).label(); },
    // { mode: "browser" | "folder", name: 文件夹名, permission: "granted" | "prompt" | "denied" }
    async info() {
      const s = await current();
      if (s.kind !== "folder") return { mode: "browser", name: await s.label() };
      let permission = "granted";
      try { permission = await s.dir.queryPermission({ mode: "readwrite" }); } catch (e) {}
      return { mode: "folder", name: await s.label(), permission };
    },
    // 请求文件夹的读写授权：必须在用户点击里调用
    async requestPermission() {
      const s = await current();
      if (s.kind !== "folder") return "granted";
      try { return await s.dir.requestPermission({ mode: "readwrite" }); } catch (e) { return "denied"; }
    },
    // 让用户选文件夹（必须在用户点击里调用）。选的就是 stocksieve-data 本身时直接用，否则在里面建这个子文件夹。
    // 返回新的存放位置，还没切换过去（切换用 switchTo，会把已有的文件搬过去）
    async pickFolder() {
      const picked = await g.showDirectoryPicker({ id: "stocksieve-data", mode: "readwrite" });
      if (picked.name === SUBDIR) return { dir: picked, label: SUBDIR };
      return { dir: await picked.getDirectoryHandle(SUBDIR, { create: true }), label: `${picked.name}/${SUBDIR}` };
    },
    // 切换存放位置；把旧位置里的数据文件搬到新位置（同名的以旧位置的为准，和页面记着的 sha256 一致）。
    // 新位置里另外已有的文件不动，页面下载前会按 sha256 认回能用的。
    // dir 为空表示换回浏览器。返回搬了几个文件。onProgress(已搬, 总数)
    async switchTo(dir, onProgress, label) {
      const from = await current();
      const to = dir ? folderStore(dir) : browser;
      if (from.kind === to.kind && (!dir || (await from.dir.isSameEntry(dir)))) return 0;
      const names = (await from.list()).filter(isData);
      let n = 0;
      for (const name of names) {
        const buf = await from.get(name);
        if (buf) await to.put(name, buf);
        n++; onProgress?.(n, names.length);
      }
      await setSetting("dir", dir || undefined);
      await setSetting("label", dir ? label || dir.name : undefined);
      await setSetting("mode", dir ? "folder" : "browser");
      // 搬完了：浏览器里的那份删掉省空间；文件夹里的不删（是用户电脑上的文件，要删让用户自己删）
      if (from.kind === "browser") for (const name of names) await from.del(name);
      return names.length;
    },
    async put(name, buf) { return (await current()).put(name, buf); },
    async get(name) { return (await current()).get(name); },
    async del(name) { return (await current()).del(name); },
    async list() { return (await current()).list(); },
    async clear() { const s = await current(); for (const n of await s.list()) if (isData(n)) await s.del(n); },
  };
})(self);
