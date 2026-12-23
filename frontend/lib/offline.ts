"use client";
/**
 * Offline field queue (IndexedDB). Observations + their media are stored locally when the network
 * (or the API) is unavailable and uploaded later. Each item has a client_uuid so re-sending is idempotent.
 */
import { api, getToken, API_URL } from "./api";

const DB = "bioquest-offline";
const STORE = "queue";

type Media = { name: string; type: string; blob: Blob };
/** obs_id is set once the record exists on the server: from then on only its remaining files are sent. */
type Item = { client_uuid: string; observation: Record<string, unknown>; media: Media[]; obs_id?: number };

/** A file that could not be uploaded; `remaining` holds it and the ones after it (none of them were sent). */
export class UploadError extends Error {
  constructor(readonly status: number, message: string, readonly remaining: Media[]) {
    super(message);
  }
  /** Worth retrying later (no connection, session expired, server or photo storage down). */
  get transient() {
    return this.status === 0 || this.status === 401 || this.status === 408 || this.status === 429 || this.status >= 500;
  }
}

function open(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(STORE, { keyPath: "client_uuid" });
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function tx<T>(mode: IDBTransactionMode, fn: (s: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await open();
  return new Promise((resolve, reject) => {
    const t = db.transaction(STORE, mode);
    const r = fn(t.objectStore(STORE));
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

export async function enqueue(item: Item) {
  await tx("readwrite", (s) => s.put(item));
}

export async function queueSize(): Promise<number> {
  try {
    return await tx("readonly", (s) => s.count());
  } catch {
    return 0;
  }
}

export async function listQueue(): Promise<Item[]> {
  try {
    return await tx("readonly", (s) => s.getAll() as IDBRequest<Item[]>);
  } catch {
    return [];
  }
}

export async function uploadMedia(obsId: number, media: Media[]) {
  for (let i = 0; i < media.length; i++) {
    const m = media[i];
    const fd = new FormData();
    fd.append("file", new File([m.blob], m.name, { type: m.type }));
    let res: Response;
    try {
      res = await fetch(`${API_URL}/api/observations/${obsId}/photos`, {
        method: "POST",
        body: fd,
        headers: { Authorization: `Bearer ${getToken()}` },
      });
    } catch {
      throw new UploadError(0, "No connection while uploading the file.", media.slice(i));
    }
    if (!res.ok) {
      const detail = await res.json().then((j) => j?.detail, () => null);
      throw new UploadError(res.status, typeof detail === "string" ? detail : `media upload failed (${res.status})`,
        media.slice(i));
    }
  }
}

/** Sends the item's files one by one, saving progress so a retry never sends a file twice. */
async function uploadRemaining(it: Item & { obs_id: number }) {
  while (it.media.length) {
    try {
      await uploadMedia(it.obs_id, it.media.slice(0, 1));
    } catch (e) {
      if (!(e instanceof UploadError) || e.transient) throw e; // retried on the next sync
      // otherwise the server refused this file for good (too large, unreadable...): drop it, keep the others
    }
    it.media = it.media.slice(1);
    await enqueue(it);
  }
}

let running: Promise<number> | null = null;

/** One sync at a time, across tabs too (the app syncs on its own when it opens and on "Sync now"):
 *  two overlapping runs would both send the same queued file. */
export async function flushQueue(): Promise<number> {
  if (typeof navigator !== "undefined" && navigator.locks) return await navigator.locks.request("bioquest-offline-sync", flushOnce);
  return (running ??= flushOnce().finally(() => (running = null))); // no Web Locks outside HTTPS: this tab only
}

async function flushOnce(): Promise<number> {
  if (!getToken()) return 0;
  const items = await listQueue();
  let done = 0;
  for (const it of items) {
    try {
      if (it.obs_id === undefined) {
        const r = await api<{ synced: { client_uuid: string; id: number; created: boolean }[] }>("/api/observations/sync", {
          method: "POST",
          json: { observations: [{ ...it.observation, client_uuid: it.client_uuid }] },
        });
        const s = r.synced[0];
        if (!s.created) it.media = []; // an earlier sync created it and sent its files
        it.obs_id = s.id;
        await enqueue(it);
      }
      await uploadRemaining(it as Item & { obs_id: number });
      await tx("readwrite", (st) => st.delete(it.client_uuid));
      done++;
    } catch {
      break; // still offline / API or photo storage down: keep the rest queued
    }
  }
  return done;
}

export function uuid() {
  return (crypto as Crypto & { randomUUID?: () => string }).randomUUID?.() ??
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}
