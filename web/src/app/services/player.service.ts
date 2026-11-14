import { Injectable, signal, computed } from '@angular/core';
import { Song, SyncedLyricLine } from '../models/music.model';
import { ApiService } from './api.service';
import { StorageService } from './storage.service';
import { LyricsService } from './lyrics.service';

export type RepeatMode = 'off' | 'all' | 'one';

const STATE_KEY = 'pkp_player_state_v1';
const MAX_PERSISTED_QUEUE = 200;
const MAX_CONSECUTIVE_ERRORS = 3;
/** Seconds of real playback before a play counts toward history (like real streaming apps). */
const HISTORY_THRESHOLD_SEC = 10;

interface PersistedState {
  queue: Song[];
  index: number;
  time: number;
  volume: number;
  muted: boolean;
  shuffle: boolean;
  repeat: RepeatMode;
}

@Injectable({
  providedIn: 'root'
})
export class PlayerService {
  private audio: HTMLAudioElement;

  // Signals for Reactive UI State
  currentSong = signal<Song | null>(null);
  isPlaying = signal<boolean>(false);
  isLoading = signal<boolean>(false);
  currentTime = signal<number>(0);
  duration = signal<number>(0);
  buffered = signal<number>(0);
  queue = signal<Song[]>([]);
  currentIndex = signal<number>(-1);
  shuffle = signal<boolean>(false);
  repeat = signal<RepeatMode>('off');
  volume = signal<number>(0.8);
  isMuted = signal<boolean>(false);
  autoplay = signal<boolean>(true);
  /** Human-readable playback problem (offline, track unavailable...). Cleared on next success. */
  playbackError = signal<string | null>(null);

  // Lyrics
  lyricsText = signal<string>('');
  lyricsSource = signal<string>('None');
  lyricsLoading = signal<boolean>(false);
  isSyncedLyrics = signal<boolean>(false);
  syncedLines = signal<SyncedLyricLine[]>([]);
  activeLyricIndex = signal<number>(-1);
  plainLyricLines = computed(() =>
    this.isSyncedLyrics() ? [] : this.lyricsText().split('\n').map(l => l.trim())
  );

  repeatMode = computed(() => this.repeat());
  progressPercent = computed(() => {
    const dur = this.duration();
    if (!dur) return 0;
    return Math.min(100, Math.max(0, (this.currentTime() / dur) * 100));
  });
  upNext = computed(() => {
    const q = this.queue();
    const i = this.currentIndex();
    return i >= 0 ? q.slice(i + 1) : q;
  });

  // Internal bookkeeping
  private loadToken = 0;
  private objectUrl: string | null = null;
  private consecutiveErrors = 0;
  private retriedCurrent = false;
  private historyRecordedFor: number | null = null;
  private playedSecondsThisTrack = 0;
  private lastTickTime = 0;
  private prefetchedFor: string | null = null;
  private pendingResumeTime: number | null = null;
  private shuffleHistory: number[] = [];
  private fetchingRadio = false;
  private lastPersist = 0;
  private lastPositionStateUpdate = 0;

  constructor(
    private api: ApiService,
    private storage: StorageService,
    private lyricsService: LyricsService
  ) {
    this.audio = new Audio();
    this.audio.preload = 'auto';
    this.restoreState();
    this.applyVolume();
    this.setupAudioListeners();
    this.setupMediaSession();
    if (typeof window !== 'undefined') {
      window.addEventListener('pagehide', () => this.persistState(true));
      window.addEventListener('online', () => {
        if (this.playbackError() && this.currentSong()) {
          this.playbackError.set(null);
        }
      });
    }
  }

  // ------------------------------------------------------------------ audio element wiring

  private setupAudioListeners(): void {
    const a = this.audio;
    a.addEventListener('loadstart', () => this.isLoading.set(true));
    a.addEventListener('waiting', () => this.isLoading.set(true));
    a.addEventListener('canplay', () => this.isLoading.set(false));
    a.addEventListener('playing', () => {
      this.isPlaying.set(true);
      this.isLoading.set(false);
      this.consecutiveErrors = 0;
      this.retriedCurrent = false;
      this.playbackError.set(null);
      this.updatePlaybackState();
    });
    a.addEventListener('pause', () => {
      this.isPlaying.set(false);
      this.updatePlaybackState();
      this.persistState(true);
    });

    a.addEventListener('timeupdate', () => {
      const cur = a.currentTime;
      this.currentTime.set(cur);

      // Count only real listening time (not seeks) toward the history threshold.
      if (!a.paused) {
        const delta = cur - this.lastTickTime;
        if (delta > 0 && delta < 2) this.playedSecondsThisTrack += delta;
      }
      this.lastTickTime = cur;
      this.maybeRecordHistory();
      this.maybePrefetchNext();

      if (this.isSyncedLyrics()) {
        const idx = this.lyricsService.getActiveLyricIndex(this.syncedLines(), cur);
        if (idx !== this.activeLyricIndex()) this.activeLyricIndex.set(idx);
      }

      const now = Date.now();
      if (now - this.lastPersist > 5000) this.persistState();
      if (now - this.lastPositionStateUpdate > 1000) {
        this.lastPositionStateUpdate = now;
        this.updatePositionState();
      }
    });

    a.addEventListener('progress', () => {
      try {
        if (a.buffered.length) this.buffered.set(a.buffered.end(a.buffered.length - 1));
      } catch {}
    });

    a.addEventListener('loadedmetadata', () => {
      this.duration.set(isFinite(a.duration) ? a.duration : 0);
      if (this.pendingResumeTime !== null) {
        const t = this.pendingResumeTime;
        this.pendingResumeTime = null;
        if (t > 0 && t < a.duration - 5) a.currentTime = t;
      }
      this.updatePositionState();
    });

    a.addEventListener('ended', () => this.handleSongEnded());

    a.addEventListener('error', () => this.handlePlaybackError());
  }

  private handlePlaybackError(): void {
    const song = this.currentSong();
    if (!song || !this.audio.src) return;
    this.isLoading.set(false);
    this.isPlaying.set(false);

    if (typeof navigator !== 'undefined' && !navigator.onLine) {
      this.playbackError.set("You're offline. Playback will resume when you reconnect.");
      return;
    }

    // One silent retry for the same track (the server refreshes expired stream URLs).
    if (!this.retriedCurrent) {
      this.retriedCurrent = true;
      const resumeAt = this.audio.currentTime || 0;
      console.warn('Playback error, retrying once:', song.id);
      this.startTrack(song, { resumeAt, autoplay: true, keepRetryFlag: true });
      return;
    }

    this.consecutiveErrors++;
    if (this.consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
      this.playbackError.set('Playback keeps failing. Check your connection and try again.');
      this.consecutiveErrors = 0;
      return;
    }
    this.playbackError.set(`"${song.title}" is unavailable, skipping…`);
    this.next(true);
  }

  // ------------------------------------------------------------------ media session (lock screen / hardware keys)

  private setupMediaSession(): void {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
    const ms = navigator.mediaSession;
    const set = (action: MediaSessionAction, handler: MediaSessionActionHandler | null) => {
      try { ms.setActionHandler(action, handler); } catch {}
    };
    set('play', () => this.play());
    set('pause', () => this.pause());
    set('previoustrack', () => this.previous());
    set('nexttrack', () => this.next());
    set('seekto', d => { if (d.seekTime !== undefined) this.seek(d.seekTime); });
    set('seekbackward', d => this.seek(this.audio.currentTime - (d.seekOffset || 10)));
    set('seekforward', d => this.seek(this.audio.currentTime + (d.seekOffset || 10)));
  }

  private updateMediaSessionMetadata(song: Song): void {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
    navigator.mediaSession.metadata = new MediaMetadata({
      title: song.title,
      artist: song.artist,
      album: song.album || 'PKP Music',
      artwork: song.cover_art_url ? [
        { src: song.cover_art_url, sizes: '512x512', type: 'image/jpeg' }
      ] : []
    });
  }

  private updatePlaybackState(): void {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
    navigator.mediaSession.playbackState = this.audio.paused ? 'paused' : 'playing';
  }

  private updatePositionState(): void {
    if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return;
    const d = this.audio.duration;
    if (!d || !isFinite(d)) return;
    try {
      navigator.mediaSession.setPositionState({
        duration: d,
        playbackRate: this.audio.playbackRate || 1,
        position: Math.min(Math.max(this.audio.currentTime, 0), d)
      });
    } catch {}
  }

  // ------------------------------------------------------------------ loading tracks

  async playSong(song: Song, newQueue?: Song[]): Promise<void> {
    if (newQueue) {
      const q = [...newQueue];
      let idx = q.findIndex(s => s.id === song.id);
      if (idx === -1) { q.unshift(song); idx = 0; }
      this.queue.set(q);
      this.currentIndex.set(idx);
      this.shuffleHistory = [];
    } else {
      const q = this.queue();
      // Prefer the occurrence at/after the current index so duplicates behave predictably.
      let idx = q.findIndex((s, i) => s.id === song.id && i >= this.currentIndex());
      if (idx === -1) idx = q.findIndex(s => s.id === song.id);
      if (idx === -1) {
        const insertAt = this.currentIndex() + 1;
        const newQ = [...q];
        newQ.splice(insertAt, 0, song);
        this.queue.set(newQ);
        idx = insertAt;
      }
      this.currentIndex.set(idx);
    }
    this.consecutiveErrors = 0;
    await this.startTrack(song, { autoplay: true });
  }

  private async startTrack(song: Song, opts: { autoplay: boolean; resumeAt?: number; keepRetryFlag?: boolean }): Promise<void> {
    const token = ++this.loadToken;
    const isNewTrack = this.currentSong()?.id !== song.id || opts.resumeAt === undefined;

    this.currentSong.set(song);
    this.isLoading.set(opts.autoplay);
    this.playbackError.set(null);
    if (!opts.keepRetryFlag) this.retriedCurrent = false;
    if (isNewTrack && opts.resumeAt === undefined) {
      this.currentTime.set(0);
      this.duration.set(song.duration_ms ? song.duration_ms / 1000 : 0);
      this.buffered.set(0);
      this.playedSecondsThisTrack = 0;
      this.lastTickTime = 0;
      this.historyRecordedFor = null;
      this.prefetchedFor = null;
      this.loadLyrics(song.id);
    } else if (this.historyRecordedFor !== null) {
      // Reloading the same track (retry / resume): don't count it as a second play.
      this.historyRecordedFor = token;
    }
    this.pendingResumeTime = opts.resumeAt ?? null;
    this.updateMediaSessionMetadata(song);

    let src: string;
    let offlineBlob: Blob | null = null;
    try {
      offlineBlob = await this.storage.getOfflineAudioBlob(song.id);
    } catch {}
    // A newer track was requested while we were awaiting IndexedDB: abandon this one.
    if (token !== this.loadToken) return;

    if (this.objectUrl) {
      URL.revokeObjectURL(this.objectUrl);
      this.objectUrl = null;
    }
    if (offlineBlob) {
      this.objectUrl = URL.createObjectURL(offlineBlob);
      src = this.objectUrl;
    } else {
      src = this.api.getStreamUrl(song.id, this.storage.getAudioQuality());
    }
    this.audio.src = src;
    this.persistState(true);

    if (!opts.autoplay) {
      this.isLoading.set(false);
      return;
    }
    try {
      await this.audio.play();
    } catch (e: any) {
      if (token !== this.loadToken) return;
      // NotAllowedError = browser autoplay policy; AbortError = superseded by another load.
      if (e?.name === 'NotAllowedError') {
        this.isPlaying.set(false);
        this.isLoading.set(false);
      }
    }
  }

  private maybeRecordHistory(): void {
    const song = this.currentSong();
    if (!song || this.historyRecordedFor === this.loadToken) return;
    const dur = this.audio.duration || 0;
    const threshold = dur > 0 ? Math.min(HISTORY_THRESHOLD_SEC, dur / 2) : HISTORY_THRESHOLD_SEC;
    if (this.playedSecondsThisTrack >= threshold) {
      this.historyRecordedFor = this.loadToken;
      this.storage.addToHistory(song);
    }
  }

  /** Warm the server's stream-URL cache for the next track so the transition is instant. */
  private maybePrefetchNext(): void {
    const song = this.currentSong();
    if (!song || this.prefetchedFor === song.id) return;
    if (this.playedSecondsThisTrack < 5) return;
    this.prefetchedFor = song.id;
    const next = this.peekNext();
    if (next) {
      this.storage.getOfflineAudioBlob(next.id).then(blob => {
        if (!blob) this.api.prefetchStream(next.id);
      }).catch(() => this.api.prefetchStream(next.id));
    }
  }

  private peekNext(): Song | null {
    const q = this.queue();
    if (this.shuffle() || this.repeat() === 'one') return null;
    const i = this.currentIndex() + 1;
    if (i < q.length) return q[i];
    if (this.repeat() === 'all' && q.length) return q[0];
    return null;
  }

  // ------------------------------------------------------------------ transport controls

  async play(): Promise<void> {
    const song = this.currentSong();
    if (!song) {
      if (this.queue().length > 0) {
        const idx = Math.max(0, this.currentIndex());
        this.currentIndex.set(idx);
        await this.startTrack(this.queue()[idx], { autoplay: true });
      }
      return;
    }
    // Restored from a previous session (or after an error): load the source first.
    if (!this.audio.src || this.audio.error) {
      await this.startTrack(song, { autoplay: true, resumeAt: this.pendingResumeTime ?? this.currentTime() });
      return;
    }
    try {
      await this.audio.play();
    } catch (e) {
      console.warn('Play error:', e);
    }
  }

  pause(): void {
    this.audio.pause();
    this.isPlaying.set(false);
  }

  togglePlay(): void {
    if (this.isPlaying()) this.pause();
    else this.play();
  }

  seek(seconds: number | string): void {
    const s = Number(seconds);
    if (!isFinite(s)) return;
    const max = this.audio.duration && isFinite(this.audio.duration) ? this.audio.duration : s;
    const clamped = Math.max(0, Math.min(s, max));
    if (!this.audio.src) {
      this.pendingResumeTime = clamped;
    } else {
      this.audio.currentTime = clamped;
    }
    this.currentTime.set(clamped);
    this.lastTickTime = clamped;
    this.updatePositionState();
  }

  setVolume(vol: number | string): void {
    const v = Math.max(0, Math.min(1, Number(vol)));
    if (!isFinite(v)) return;
    this.volume.set(v);
    this.isMuted.set(v === 0);
    this.applyVolume();
    this.persistState();
  }

  changeVolume(delta: number): void {
    this.setVolume(Math.round((this.volume() + delta) * 100) / 100);
  }

  toggleMute(): void {
    if (this.isMuted() && this.volume() === 0) this.volume.set(0.5);
    this.isMuted.set(!this.isMuted());
    this.applyVolume();
    this.persistState();
  }

  private applyVolume(): void {
    this.audio.volume = this.isMuted() ? 0 : this.volume();
  }

  toggleShuffle(): void {
    this.shuffle.set(!this.shuffle());
    this.shuffleHistory = [];
    this.persistState();
  }

  toggleRepeat(): void {
    const current = this.repeat();
    this.repeat.set(current === 'off' ? 'all' : current === 'all' ? 'one' : 'off');
    this.persistState();
  }

  /** @param auto true when advancing automatically (track ended / error), false for a user tap. */
  next(auto = false): void {
    const q = this.queue();
    if (q.length === 0) return;

    if (auto && this.repeat() === 'one' && this.currentSong()) {
      this.seek(0);
      this.play();
      return;
    }

    let nextIdx: number;
    if (this.shuffle() && q.length > 1) {
      const cur = this.currentIndex();
      const recent = new Set(this.shuffleHistory.slice(-Math.floor(q.length / 2)));
      let candidates = q.map((_, i) => i).filter(i => i !== cur && !recent.has(i));
      if (!candidates.length) candidates = q.map((_, i) => i).filter(i => i !== cur);
      nextIdx = candidates[Math.floor(Math.random() * candidates.length)];
      this.shuffleHistory.push(cur);
    } else {
      nextIdx = this.currentIndex() + 1;
    }

    if (nextIdx < q.length) {
      this.currentIndex.set(nextIdx);
      this.startTrack(q[nextIdx], { autoplay: true });
    } else if (this.repeat() === 'all') {
      this.currentIndex.set(0);
      this.startTrack(q[0], { autoplay: true });
    } else if (this.autoplay() && this.currentSong()) {
      this.fetchAndQueueSongRadio(this.currentSong()!.id);
    } else {
      this.pause();
      this.seek(0);
    }
  }

  playNext(): void {
    this.next(false);
  }

  previous(): void {
    if (this.audio.currentTime > 3) {
      this.seek(0);
      return;
    }
    const q = this.queue();
    if (q.length === 0) return;

    let prevIdx: number;
    if (this.shuffle() && this.shuffleHistory.length) {
      prevIdx = this.shuffleHistory.pop()!;
    } else {
      prevIdx = this.currentIndex() - 1;
    }
    if (prevIdx >= 0 && prevIdx < q.length) {
      this.currentIndex.set(prevIdx);
      this.startTrack(q[prevIdx], { autoplay: true });
    } else {
      this.seek(0);
    }
  }

  playPrevious(): void {
    this.previous();
  }

  private handleSongEnded(): void {
    this.maybeRecordHistory();
    this.next(true);
  }

  private fetchAndQueueSongRadio(videoId: string): void {
    if (this.fetchingRadio) return;
    this.fetchingRadio = true;
    this.isLoading.set(true);
    this.api.getUpNext(videoId).subscribe({
      next: tracks => {
        this.fetchingRadio = false;
        this.isLoading.set(false);
        const existing = new Set(this.queue().map(s => s.id));
        const fresh = (tracks || []).filter(t => !existing.has(t.id));
        if (fresh.length > 0) {
          this.queue.set([...this.queue(), ...fresh]);
          this.next(true);
        } else {
          this.pause();
        }
      },
      error: () => {
        this.fetchingRadio = false;
        this.isLoading.set(false);
      }
    });
  }

  // ------------------------------------------------------------------ queue management

  addToQueue(song: Song): void {
    this.queue.set([...this.queue(), song]);
    this.persistState();
  }

  /** Insert right after the current track ("Play Next"). */
  insertNext(song: Song): void {
    const q = [...this.queue()];
    const at = Math.max(0, this.currentIndex() + 1);
    q.splice(at, 0, song);
    this.queue.set(q);
    if (this.currentIndex() === -1) this.currentIndex.set(0);
    this.persistState();
  }

  playQueueIndex(index: number): void {
    const q = this.queue();
    if (index < 0 || index >= q.length) return;
    this.currentIndex.set(index);
    this.startTrack(q[index], { autoplay: true });
  }

  removeFromQueue(index: number): void {
    const q = [...this.queue()];
    if (index < 0 || index >= q.length) return;
    q.splice(index, 1);
    this.queue.set(q);
    this.shuffleHistory = this.shuffleHistory.filter(i => i !== index).map(i => (i > index ? i - 1 : i));
    const cur = this.currentIndex();
    if (index < cur) {
      this.currentIndex.set(cur - 1);
    } else if (index === cur) {
      if (q.length > 0) {
        const newIdx = Math.min(index, q.length - 1);
        this.currentIndex.set(newIdx);
        this.startTrack(q[newIdx], { autoplay: this.isPlaying() });
      } else {
        this.stop();
      }
    }
    this.persistState();
  }

  moveInQueue(from: number, to: number): void {
    const q = [...this.queue()];
    if (from === to || from < 0 || to < 0 || from >= q.length || to >= q.length) return;
    const [item] = q.splice(from, 1);
    q.splice(to, 0, item);
    const cur = this.currentIndex();
    let newCur = cur;
    if (from === cur) newCur = to;
    else if (from < cur && to >= cur) newCur = cur - 1;
    else if (from > cur && to <= cur) newCur = cur + 1;
    this.queue.set(q);
    this.currentIndex.set(newCur);
    this.persistState();
  }

  clearQueue(): void {
    const cur = this.currentSong();
    this.queue.set(cur ? [cur] : []);
    this.currentIndex.set(cur ? 0 : -1);
    this.shuffleHistory = [];
    this.persistState();
  }

  /** Stop playback entirely and forget the session (used on logout). */
  stop(): void {
    this.loadToken++;
    this.audio.pause();
    this.audio.removeAttribute('src');
    this.audio.load();
    if (this.objectUrl) { URL.revokeObjectURL(this.objectUrl); this.objectUrl = null; }
    this.currentSong.set(null);
    this.queue.set([]);
    this.currentIndex.set(-1);
    this.isPlaying.set(false);
    this.isLoading.set(false);
    this.currentTime.set(0);
    this.duration.set(0);
    try { localStorage.removeItem(STATE_KEY); } catch {}
  }

  // ------------------------------------------------------------------ lyrics

  loadLyrics(videoId: string): void {
    this.lyricsText.set('');
    this.lyricsSource.set('None');
    this.syncedLines.set([]);
    this.isSyncedLyrics.set(false);
    this.activeLyricIndex.set(-1);
    this.lyricsLoading.set(true);

    this.api.getLyrics(videoId).subscribe(res => {
      if (this.currentSong()?.id !== videoId) return; // user already moved on
      this.lyricsLoading.set(false);
      if (!res?.lyrics) return;
      this.lyricsText.set(res.lyrics);
      this.lyricsSource.set(res.source || 'LRCLIB');
      if (res.isSynced || /^\s*\[\d{1,2}:\d{2}/m.test(res.lyrics)) {
        const parsed = this.lyricsService.parseLRC(res.lyrics);
        if (parsed.length > 0) {
          this.syncedLines.set(parsed);
          this.isSyncedLyrics.set(true);
          this.activeLyricIndex.set(this.lyricsService.getActiveLyricIndex(parsed, this.audio.currentTime));
        }
      }
    });
  }

  // ------------------------------------------------------------------ persistence (resume where you left off)

  private persistState(force = false): void {
    const now = Date.now();
    if (!force && now - this.lastPersist < 1000) return;
    this.lastPersist = now;
    try {
      const q = this.queue();
      let start = 0;
      let idx = this.currentIndex();
      if (q.length > MAX_PERSISTED_QUEUE) {
        start = Math.max(0, Math.min(idx - 20, q.length - MAX_PERSISTED_QUEUE));
        idx -= start;
      }
      const state: PersistedState = {
        queue: q.slice(start, start + MAX_PERSISTED_QUEUE),
        index: idx,
        time: this.audio.currentTime || this.currentTime() || 0,
        volume: this.volume(),
        muted: this.isMuted(),
        shuffle: this.shuffle(),
        repeat: this.repeat()
      };
      localStorage.setItem(STATE_KEY, JSON.stringify(state));
    } catch {}
  }

  private restoreState(): void {
    try {
      const raw = localStorage.getItem(STATE_KEY);
      if (!raw) return;
      const s = JSON.parse(raw) as PersistedState;
      if (typeof s.volume === 'number') this.volume.set(Math.max(0, Math.min(1, s.volume)));
      this.isMuted.set(!!s.muted);
      this.shuffle.set(!!s.shuffle);
      if (s.repeat === 'off' || s.repeat === 'all' || s.repeat === 'one') this.repeat.set(s.repeat);
      if (Array.isArray(s.queue) && s.queue.length && s.index >= 0 && s.index < s.queue.length) {
        this.queue.set(s.queue);
        this.currentIndex.set(s.index);
        const song = s.queue[s.index];
        this.currentSong.set(song);
        this.currentTime.set(s.time || 0);
        this.duration.set(song.duration_ms ? song.duration_ms / 1000 : 0);
        this.pendingResumeTime = s.time || 0;
        this.updateMediaSessionMetadata(song);
        this.loadLyrics(song.id);
      }
    } catch {}
  }
}
