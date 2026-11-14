import { Component, OnInit, OnDestroy, signal, computed, effect, untracked, HostListener, ElementRef } from '@angular/core';
import { Subject, Subscription, of } from 'rxjs';
import { debounceTime, distinctUntilChanged, switchMap, catchError, map } from 'rxjs/operators';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ApiService } from './services/api.service';
import { PlayerService } from './services/player.service';
import { StorageService } from './services/storage.service';
import { LyricsService } from './services/lyrics.service';
import { AuthService } from './services/auth.service';
import { ChatService } from './services/chat.service';
import { 
  Song, 
  DashboardSection, 
  DashboardItem, 
  ArtistDetail, 
  AlbumDetail, 
  AlbumSearchResult, 
  ArtistSearchResult, 
  ServerTelemetry,
  UserPlaylist,
  MLJobRun,
  ServiceHealth,
  ChatUser,
  Friendship,
  ChatMessage
} from './models/music.model';

type AppTab = 'home' | 'explore' | 'library' | 'history' | 'chat' | 'ai' | 'server';
type SearchType = 'songs' | 'albums' | 'artists';
type PlayerDisplayMode = 'docked' | 'floating';

/** Inline SVG placeholder so missing artwork never depends on a third-party image host. */
export const ART_PLACEHOLDER = 'data:image/svg+xml;utf8,' + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">' +
  '<stop offset="0" stop-color="#2a1d2b"/><stop offset="1" stop-color="#151a28"/></linearGradient></defs>' +
  '<rect width="120" height="120" fill="url(#g)"/><path d="M50 78V42l32-6v34" fill="none" stroke="#ff4d4d" stroke-width="5" ' +
  'stroke-linecap="round" stroke-linejoin="round" opacity=".8"/><circle cx="43" cy="78" r="8" fill="#ff4d4d" opacity=".8"/>' +
  '<circle cx="75" cy="70" r="8" fill="#ff4d4d" opacity=".8"/></svg>'
);

export const AVATAR_PLACEHOLDER = 'data:image/svg+xml;utf8,' + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#1d2233"/>' +
  '<circle cx="32" cy="25" r="11" fill="#5b6478"/><path d="M12 56c3-11 11-16 20-16s17 5 20 16" fill="#5b6478"/></svg>'
);

@Component({
  selector: 'app-root',
  standalone: true,
  imports: [CommonModule, FormsModule],
  templateUrl: './app.html',
  // Styles live in the global stylesheet (src/app/app.css via angular.json) so they're
  // cached separately from the JS bundle and download in parallel.
})
export class App implements OnInit, OnDestroy {
  readonly artPlaceholder = ART_PLACEHOLDER;
  readonly avatarPlaceholder = AVATAR_PLACEHOLDER;
  readonly skeletonCards = [1, 2, 3, 4, 5, 6, 7];
  readonly skeletonRows = [1, 2, 3, 4, 5, 6, 7, 8];
  // Navigation & Tab State
  selectedTab = signal<AppTab>('home');
  
  // Mobile App Auth State (Strict Login, Register, Forgot Password)
  authMode = signal<'login' | 'register' | 'forgot' | 'verifyOtp'>('login');
  loginEmail = signal<string>('');
  loginPassword = signal<string>('');
  
  registerUsername = signal<string>('');
  registerEmail = signal<string>('');
  registerPassword = signal<string>('');
  
  resetEmail = signal<string>('');
  resetOtp = signal<string>('');
  resetNewPassword = signal<string>('');

  authError = signal<string | null>(null);
  authSuccessMsg = signal<string | null>(null);
  authLoading = signal<boolean>(false);

  // Search State
  searchQuery = signal<string>('');
  isSearching = signal<boolean>(false);
  searchType = signal<SearchType>('songs');
  searchResults = signal<Song[]>([]);
  searchAlbumResults = signal<AlbumSearchResult[]>([]);
  searchArtistResults = signal<ArtistSearchResult[]>([]);
  searchSuggestions = signal<string[]>([]);
  showSuggestions = signal<boolean>(false);
  searchLoading = signal<boolean>(false);
  private suggestionInput$ = new Subject<string>();
  private searchRequest$ = new Subject<{ q: string; type: SearchType }>();
  private subs: Subscription[] = [];
  private telemetryTimer: any = null;

  // Scrubber: while dragging we only move the thumb; the (expensive) seek happens on release.
  scrubbing = signal<boolean>(false);
  scrubValue = signal<number>(0);
  displayTime = computed(() => this.scrubbing() ? this.scrubValue() : this.player.currentTime());

  // Fullscreen player: artwork vs. lyrics view
  fsShowLyrics = signal<boolean>(false);

  // "Jump back in" quick picks on Home
  quickPicks = computed(() => this.storage.recentUnique().slice(0, 6));

  // Home Dashboard (Personalized for User)
  dashboardSections = signal<DashboardSection[]>([]);
  dashboardLoading = signal<boolean>(false);
  dashboardError = signal<string | null>(null);

  // Explore Sections (Global Discover)
  exploreSections = signal<DashboardSection[]>([]);
  exploreLoading = signal<boolean>(false);

  // Category Pills
  categories = [
    { name: 'Telugu', icon: '🎵', query: 'telugu songs' },
    { name: 'English', icon: '🎧', query: 'english songs' },
    { name: 'Tamil', icon: '🎼', query: 'tamil songs' },
    { name: 'Hindi', icon: '📻', query: 'hindi songs' },
    { name: 'Pop', icon: '🎤', query: 'pop music' },
    { name: 'R&B', icon: '🎶', query: 'r&b music' },
    { name: 'Artists', icon: '👥', query: 'top artists' },
    { name: 'Albums', icon: '💿', query: 'top albums' }
  ];

  // Mood Cards
  moodGenres = [
    { title: 'Chill & Relax', icon: '🍃', query: 'chill acoustic vibes' },
    { title: 'Workout & Fitness', icon: '⚡', query: 'workout high energy music' },
    { title: 'Party & Dance', icon: '🎉', query: 'party dance club hits' },
    { title: 'Romance & Love', icon: '❤️', query: 'romantic love songs' },
    { title: 'Deep Focus', icon: '🧠', query: 'deep focus study lo-fi' },
    { title: 'Gaming & Cyber', icon: '🎮', query: 'gaming electronic synthwave' },
    { title: 'Rock & Metal', icon: '🎸', query: 'rock classics energy' },
    { title: 'Peaceful Sleep', icon: '🌙', query: 'peaceful sleep ambient soundscape' }
  ];

  // Detail Views
  selectedArtist = signal<ArtistDetail | null>(null);
  selectedAlbum = signal<AlbumDetail | null>(null);
  selectedMoodTitle = signal<string | null>(null);
  moodPlaylists = signal<DashboardItem[]>([]);
  detailLoading = signal<boolean>(false);
  selectedPlaylistId = signal<number | null>(null);
  /** Live view of the open user playlist (updates when songs are added/removed). */
  selectedPlaylist = computed(() => {
    const id = this.selectedPlaylistId();
    return id === null ? null : this.storage.customPlaylists().find(p => p.id === id) || null;
  });
  /** True when no detail page / search is covering the current tab. */
  showRootPage = computed(() =>
    !this.isSearching() && !this.selectedArtist() && !this.selectedAlbum() &&
    !this.selectedMoodTitle() && this.selectedPlaylistId() === null && !this.detailLoading()
  );

  // Player Display & Floating Draggable Mode
  playerMode = signal<PlayerDisplayMode>('docked');
  isFloatingCollapsed = signal<boolean>(false);
  floatingPos = signal<{ x: number, y: number }>({ x: 20, y: 100 });
  private isDragging = false;
  private dragStartX = 0;
  private dragStartY = 0;
  private initialPopupX = 0;
  private initialPopupY = 0;

  // Sheets & Drawers
  showFullScreenPlayer = signal<boolean>(false);
  activePlayerSheet = signal<'lyrics' | 'queue' | 'related' | 'options' | null>(null);
  newPlaylistName = signal<string>('');
  showNewPlaylistModal = signal<boolean>(false);

  // Add to Playlist Modal
  showAddToPlaylistModal = signal<boolean>(false);
  songToAddToPlaylist = signal<Song | null>(null);

  // Server Telemetry
  telemetry = signal<ServerTelemetry | null>(null);

  // AI / ML Analytics State
  mlRuns = signal<MLJobRun[]>([]);
  mlLoading = signal<boolean>(false);
  mlTriggering = signal<boolean>(false);
  servicesHealth = signal<ServiceHealth[]>([]);
  
  totalRecommendationsGenerated = computed(() => this.mlRuns().reduce((acc, r) => acc + (r.recommendations_generated || 0), 0));
  totalUsersProcessed = computed(() => this.mlRuns().reduce((acc, r) => acc + (r.users_processed || 0), 0));
  latestMLRun = computed(() => this.mlRuns().length > 0 ? this.mlRuns()[0] : null);

  // User Profile Dropdown Menu
  showProfileMenu = signal<boolean>(false);

  // Toast Notification
  toastMessage = signal<string | null>(null);
  private toastTimer: any = null;

  // Chat & Social UI State
  chatSearchQuery = signal<string>('');
  chatMessageDraft = signal<string>('');
  chatActiveSubTab = signal<'friends' | 'find' | 'requests'>('friends');

  constructor(
    public auth: AuthService,
    public player: PlayerService,
    public storage: StorageService,
    public lyrics: LyricsService,
    public chat: ChatService,
    private api: ApiService,
    private host: ElementRef<HTMLElement>
  ) {
    // Single place that (re)loads user data: on startup with a saved session and after sign-in.
    // untracked() keeps signals read during loading from re-triggering this effect.
    effect(() => {
      const authed = this.auth.isAuthenticated();
      untracked(() => {
        if (authed) this.loadUserDataAndDashboard();
      });
    });

    // Admin-only tabs: bounce non-admins back home (e.g. after the profile loads).
    effect(() => {
      const admin = this.auth.isAdmin();
      const tab = this.selectedTab();
      if (!admin && (tab === 'ai' || tab === 'server') && this.auth.currentUser()) {
        untracked(() => this.setTab('home'));
      }
    });

    // Surface playback problems (offline, unavailable track) as a toast.
    effect(() => {
      const err = this.player.playbackError();
      if (err) untracked(() => this.showToast(err));
    });

    // Keep the active synced-lyric line centred in whichever lyrics view is open.
    effect(() => {
      const idx = this.player.activeLyricIndex();
      if (idx < 0 || (!this.activePlayerSheet() && !this.fsShowLyrics())) return;
      requestAnimationFrame(() => {
        this.host.nativeElement.querySelectorAll<HTMLElement>('.lyric-line.active').forEach(el => {
          el.scrollIntoView({ block: 'center', behavior: 'smooth' });
        });
      });
    });

    effect(() => {
      const err = this.chat.lastError();
      if (err) untracked(() => this.showToast(err));
    });
  }

  ngOnInit() {
    if (typeof window !== 'undefined') {
      // Default floating position at bottom right
      this.floatingPos.set({
        x: Math.max(20, window.innerWidth - 380),
        y: Math.max(80, window.innerHeight - 240)
      });
    }

    this.subs.push(
      this.suggestionInput$.pipe(
        debounceTime(200),
        map(q => q.trim()),
        distinctUntilChanged(),
        switchMap(q => q.length > 1 ? this.api.getSearchSuggestions(q) : of([]))
      ).subscribe(suggs => {
        this.searchSuggestions.set(suggs.slice(0, 6));
        this.showSuggestions.set(suggs.length > 0 && !!this.searchQuery().trim());
      }),

      // switchMap cancels the previous in-flight search so stale results never overwrite newer ones.
      this.searchRequest$.pipe(
        switchMap(({ q, type }) => {
          this.searchLoading.set(true);
          const req$ = type === 'songs' ? this.api.searchSongs(q)
            : type === 'albums' ? this.api.searchAlbums(q)
            : this.api.searchArtists(q);
          return (req$ as any).pipe(
            map(results => ({ type, results: results as any[] })),
            catchError(() => of({ type, results: [] as any[] }))
          );
        })
      ).subscribe((res: any) => {
        this.searchLoading.set(false);
        if (res.type === 'songs') this.searchResults.set(res.results);
        else if (res.type === 'albums') this.searchAlbumResults.set(res.results);
        else this.searchArtistResults.set(res.results);
      })
    );

    this.telemetryTimer = setInterval(() => {
      if (this.selectedTab() === 'server' && this.auth.isAdmin() && document.visibilityState === 'visible') {
        this.loadTelemetry();
      }
    }, 6000);
  }

  ngOnDestroy() {
    this.subs.forEach(s => s.unsubscribe());
    if (this.telemetryTimer) clearInterval(this.telemetryTimer);
  }

  // --- KEYBOARD SHORTCUTS (desktop) ---
  @HostListener('document:keydown', ['$event'])
  onKeydown(e: KeyboardEvent) {
    const target = e.target as HTMLElement;
    const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable);
    if (e.key === 'Escape') {
      if (this.showFullScreenPlayer()) this.showFullScreenPlayer.set(false);
      else if (this.activePlayerSheet()) this.activePlayerSheet.set(null);
      else if (this.showSuggestions()) this.showSuggestions.set(false);
      return;
    }
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === '/') {
      e.preventDefault();
      this.host.nativeElement.querySelector<HTMLInputElement>('.topbar-search-box input')?.focus();
      return;
    }
    if (!this.player.currentSong()) return;
    switch (e.key) {
      case ' ':
      case 'k':
        e.preventDefault();
        this.player.togglePlay();
        break;
      case 'ArrowRight':
        e.preventDefault();
        if (e.shiftKey) this.player.playNext(); else this.player.seek(this.player.currentTime() + 5);
        break;
      case 'ArrowLeft':
        e.preventDefault();
        if (e.shiftKey) this.player.playPrevious(); else this.player.seek(this.player.currentTime() - 5);
        break;
      case 'ArrowUp':
        e.preventDefault();
        this.player.changeVolume(0.05);
        break;
      case 'ArrowDown':
        e.preventDefault();
        this.player.changeVolume(-0.05);
        break;
      case 'm':
        this.player.toggleMute();
        break;
      case 'l':
        this.toggleLike(this.player.currentSong()!);
        break;
    }
  }

  // --- SCRUBBER ---
  onScrubInput(value: string | number) {
    this.scrubbing.set(true);
    this.scrubValue.set(Number(value));
  }

  onScrubCommit(value: string | number) {
    this.player.seek(Number(value));
    this.scrubbing.set(false);
  }

  // --- MEDIA HELPERS ---
  onImgError(event: Event) {
    const img = event.target as HTMLImageElement;
    if (img && img.src !== this.artPlaceholder) img.src = this.artPlaceholder;
  }

  scrollShelf(el: HTMLElement, direction: 1 | -1) {
    el.scrollBy({ left: direction * Math.max(el.clientWidth * 0.8, 300), behavior: 'smooth' });
  }

  sectionSongs(sec: DashboardSection): Song[] {
    return sec.items.filter(i => i.type === 'song').map(i => this.itemToSong(i));
  }

  playSection(sec: DashboardSection) {
    const songs = this.sectionSongs(sec);
    if (songs.length) this.playAllSongs(songs);
  }

  private itemToSong(item: DashboardItem): Song {
    return { id: item.id, title: item.title, artist: item.subtitle || 'Unknown Artist', cover_art_url: item.image_url };
  }

  shufflePlay(songs: Song[]) {
    if (!songs?.length) return;
    const shuffled = [...songs].sort(() => Math.random() - 0.5);
    this.player.playSong(shuffled[0], shuffled);
    if (!this.player.shuffle()) this.player.toggleShuffle();
    this.showToast(`Shuffling ${songs.length} tracks`);
  }

  playNextInQueue(song: Song) {
    this.player.insertNext(song);
    this.showToast(`"${song.title}" will play next`);
  }

  addSongToQueue(song: Song) {
    this.player.addToQueue(song);
    this.showToast(`Added "${song.title}" to queue`);
  }

  // --- DRAGGABLE POPUP HANDLERS ---
  setPlayerMode(mode: PlayerDisplayMode) {
    this.playerMode.set(mode);
    this.showToast(mode === 'floating' ? 'Player popped out! Drag it anywhere 🚀' : 'Player docked to bottom 📌');
  }

  toggleFloatingCollapse() {
    this.isFloatingCollapsed.set(!this.isFloatingCollapsed());
  }

  onDragStart(event: MouseEvent | TouchEvent) {
    this.isDragging = true;
    const clientX = 'touches' in event ? event.touches[0].clientX : event.clientX;
    const clientY = 'touches' in event ? event.touches[0].clientY : event.clientY;
    this.dragStartX = clientX;
    this.dragStartY = clientY;
    this.initialPopupX = this.floatingPos().x;
    this.initialPopupY = this.floatingPos().y;
    event.stopPropagation();
  }

  @HostListener('window:mousemove', ['$event'])
  @HostListener('window:touchmove', ['$event'])
  onDragMove(event: MouseEvent | TouchEvent) {
    if (!this.isDragging) return;
    const clientX = 'touches' in event ? event.touches[0].clientX : event.clientX;
    const clientY = 'touches' in event ? event.touches[0].clientY : event.clientY;

    const deltaX = clientX - this.dragStartX;
    const deltaY = clientY - this.dragStartY;

    const newX = this.initialPopupX + deltaX;
    const newY = this.initialPopupY + deltaY;

    // Viewport boundaries clamping
    const width = this.isFloatingCollapsed() ? 220 : 360;
    const height = this.isFloatingCollapsed() ? 70 : 220;
    const clampedX = Math.max(10, Math.min(window.innerWidth - width - 10, newX));
    const clampedY = Math.max(10, Math.min(window.innerHeight - height - 10, newY));

    this.floatingPos.set({ x: clampedX, y: clampedY });
  }

  @HostListener('window:mouseup')
  @HostListener('window:touchend')
  onDragEnd() {
    this.isDragging = false;
  }

  // --- GREETING ---
  getUserGreeting(): string {
    const hour = new Date().getHours();
    if (hour < 12) return 'Good morning';
    if (hour < 18) return 'Good afternoon';
    return 'Good evening';
  }

  getUserDisplayName(): string {
    const user = this.auth.currentUser();
    if (user?.name) return user.name;
    if (user?.username) return user.username;
    if (user?.email) return user.email.split('@')[0];
    return 'Music Lover';
  }

  // --- INITIALIZE ALL PERSONALIZED USER DATA ---
  loadUserDataAndDashboard() {
    this.loadDashboard();
    this.loadExplore();
    this.storage.syncUserData();
  }

  // --- TOAST NOTIFICATIONS ---
  showToast(msg: string) {
    if (this.toastTimer) clearTimeout(this.toastTimer);
    this.toastMessage.set(msg);
    this.toastTimer = setTimeout(() => {
      this.toastMessage.set(null);
    }, 3000);
  }

  // --- MOBILE APP AUTHENTICATION FLOWS ---
  handleLogin() {
    const email = this.loginEmail().trim().toLowerCase();
    const password = this.loginPassword();

    if (!email || !password) {
      this.authError.set('Please enter email and password');
      return;
    }

    this.authLoading.set(true);
    this.authError.set(null);
    this.authSuccessMsg.set(null);

    this.api.login(email, password).subscribe({
      next: (res) => {
        this.auth.setSession(res.access_token);
        this.authLoading.set(false);
        this.loginPassword.set('');
        this.showToast('Welcome back to PKP Music!');
      },
      error: (err) => {
        this.authLoading.set(false);
        this.authError.set(err.error?.detail || 'Invalid email or password');
      }
    });
  }

  handleRegister() {
    const username = this.registerUsername().trim();
    const email = this.registerEmail().trim().toLowerCase();
    const password = this.registerPassword();

    if (!username || !email || !password) {
      this.authError.set('Please fill out all fields');
      return;
    }

    this.authLoading.set(true);
    this.authError.set(null);
    this.authSuccessMsg.set(null);

    this.api.register(username, email, password).subscribe({
      next: () => {
        this.api.login(email, password).subscribe({
          next: (res) => {
            this.auth.setSession(res.access_token);
            this.authLoading.set(false);
            this.registerPassword.set('');
            this.showToast('Account created successfully!');
          },
          error: () => {
            this.authLoading.set(false);
            this.authMode.set('login');
            this.authSuccessMsg.set('Account created! Please sign in.');
          }
        });
      },
      error: (err) => {
        this.authLoading.set(false);
        this.authError.set(this.formatApiError(err, 'Registration failed'));
      }
    });
  }

  handleForgotPasswordSendOTP() {
    const email = this.resetEmail().trim().toLowerCase();
    if (!email) {
      this.authError.set('Please enter your account email');
      return;
    }

    this.authLoading.set(true);
    this.authError.set(null);

    this.api.forgotPassword(email).subscribe({
      next: () => {
        this.authLoading.set(false);
        this.authSuccessMsg.set('OTP sent to your email (or check server logs)');
        this.authMode.set('verifyOtp');
      },
      error: (err) => {
        this.authLoading.set(false);
        this.authError.set(err.error?.detail || 'Failed to request reset OTP');
      }
    });
  }

  handleVerifyOTPAndResetPassword() {
    const email = this.resetEmail().trim().toLowerCase();
    const otp = this.resetOtp().trim();
    const newPass = this.resetNewPassword();

    if (!email || !otp || !newPass) {
      this.authError.set('Please enter OTP and new password');
      return;
    }

    this.authLoading.set(true);
    this.authError.set(null);

    this.api.verifyOtp(email, otp, newPass).subscribe({
      next: () => {
        this.authLoading.set(false);
        this.authMode.set('login');
        this.authSuccessMsg.set('Password reset successfully! You can now sign in.');
        this.showToast('Password updated! Please sign in.');
      },
      error: (err) => {
        this.authLoading.set(false);
        this.authError.set(err.error?.detail || 'Invalid or expired OTP');
      }
    });
  }

  handleLogout() {
    this.auth.logout();
    this.player.stop();
    this.storage.clearUserData();
    this.dashboardSections.set([]);
    this.exploreSections.set([]);
    this.showFullScreenPlayer.set(false);
    this.activePlayerSheet.set(null);
    this.showProfileMenu.set(false);
    this.selectedTab.set('home');
    this.showToast('Signed out of PKP Music');
  }

  /** FastAPI returns `detail` as a string, or as a list of validation errors for 422s. */
  private formatApiError(err: any, fallback: string): string {
    const detail = err?.error?.detail;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail) && detail.length) {
      return String(detail[0]?.msg || fallback).replace(/^Value error, /, '');
    }
    if (err?.status === 0) return "Can't reach the server. Check your connection.";
    if (err?.status === 429) return 'Too many attempts. Please wait a few minutes.';
    return fallback;
  }

  toggleProfileMenu(e?: Event) {
    if (e) e.stopPropagation();
    this.showProfileMenu.update(v => !v);
  }

  @HostListener('document:click')
  onDocumentClick() {
    this.showProfileMenu.set(false);
  }

  // --- NAVIGATION & TABS ---
  setTab(tab: AppTab) {
    if ((tab === 'ai' || tab === 'server') && !this.auth.isAdmin()) {
      tab = 'home';
    }
    this.selectedTab.set(tab);
    this.clearSearch();
    this.clearDetailView();
    if (typeof window !== 'undefined') {
      window.scrollTo({ top: 0, behavior: 'smooth' });
    }

    if (tab === 'home') {
      this.loadDashboard();
    } else if (tab === 'explore') {
      this.loadExplore();
    } else if (tab === 'library') {
      this.storage.loadFavorites();
      this.storage.loadPlaylists();
    } else if (tab === 'history') {
      this.storage.loadHistory();
    } else if (tab === 'ai') {
      this.loadMLAnalytics();
    } else if (tab === 'server') {
      this.loadTelemetry();
      this.loadServicesHealth();
    }
  }

  clearDetailView() {
    this.selectedArtist.set(null);
    this.selectedAlbum.set(null);
    this.selectedMoodTitle.set(null);
    this.selectedPlaylistId.set(null);
    this.detailLoading.set(false);
    this.detailRequest?.unsubscribe();
  }

  private detailRequest?: Subscription;

  openPlaylist(pl: UserPlaylist) {
    this.clearSearch();
    this.clearDetailView();
    this.selectedPlaylistId.set(pl.id);
    this.scrollMainToTop();
  }

  playlistSongs(pl: UserPlaylist): Song[] {
    return (pl.items || []).map(i => i.song).filter(Boolean);
  }

  playlistCovers(pl: UserPlaylist): string[] {
    const seen = new Set<string>();
    const covers: string[] = [];
    for (const item of pl.items || []) {
      const url = item.song?.cover_art_url;
      if (url && !seen.has(url)) { seen.add(url); covers.push(url); }
      if (covers.length >= 4) break;
    }
    return covers;
  }

  totalDuration(songs?: Song[] | null): string {
    const ms = (songs || []).reduce((acc, s) => acc + (s?.duration_ms || 0), 0);
    if (!ms) return '';
    const mins = Math.round(ms / 60000);
    return mins >= 60 ? `${Math.floor(mins / 60)} hr ${mins % 60} min` : `${mins} min`;
  }

  bestThumb(thumbs?: any[] | null): string | null {
    if (!thumbs?.length) return null;
    const best = [...thumbs].sort((a, b) => (b?.width || 0) - (a?.width || 0))[0];
    return best?.url || thumbs[thumbs.length - 1]?.url || null;
  }

  /** Deterministic, pleasant gradient per mood/genre name. */
  moodGradient(title: string): string {
    let h = 0;
    for (let i = 0; i < (title || '').length; i++) h = (h * 31 + title.charCodeAt(i)) % 360;
    return `linear-gradient(135deg, hsl(${h} 70% 42%) 0%, hsl(${(h + 40) % 360} 75% 28%) 100%)`;
  }

  removeDownload(song: Song) {
    this.storage.removeDownload(song.id).then(() => this.showToast(`Removed "${song.title}" from downloads`));
  }

  trackBySong = (_: number, s: Song) => s?.id;
  trackById = (_: number, x: { id: number | string }) => x?.id;
  trackByItem = (_: number, i: DashboardItem) => i.type + ':' + i.id;
  trackBySection = (_: number, sec: DashboardSection) => sec.title;

  // --- PERSONALIZED USER DASHBOARD (Home Tab) ---
  loadDashboard(refresh = false) {
    // Keep showing the current feed while refreshing; only show skeletons on first load.
    if (!this.dashboardSections().length) this.dashboardLoading.set(true);
    this.dashboardError.set(null);

    this.api.getDashboard(refresh).subscribe({
      next: (sections) => {
        this.dashboardSections.set(sections || []);
        this.dashboardLoading.set(false);
      },
      error: (err) => {
        if (!this.dashboardSections().length) {
          this.dashboardError.set(err?.status === 0
            ? "You're offline or the server is unreachable."
            : "We couldn't load your feed right now.");
        }
        this.dashboardLoading.set(false);
      }
    });
  }

  // --- GLOBAL EXPLORE (Explore Tab) ---
  loadExplore() {
    if (!this.exploreSections().length) this.exploreLoading.set(true);
    this.api.getExplore().subscribe({
      next: (sections) => {
        this.exploreSections.set(sections);
        this.exploreLoading.set(false);
      },
      error: () => {
        this.exploreLoading.set(false);
      }
    });
  }

  // --- SEARCH ---
  onSearchInput(query: string) {
    this.searchQuery.set(query);
    if (query.trim().length <= 1) {
      this.searchSuggestions.set([]);
      this.showSuggestions.set(false);
    }
    this.suggestionInput$.next(query);
  }

  performSearch(query?: string) {
    const q = (query !== undefined ? query : this.searchQuery()).trim();
    if (!q) return;

    this.searchQuery.set(q);
    this.isSearching.set(true);
    this.showSuggestions.set(false);
    this.selectedArtist.set(null);
    this.selectedAlbum.set(null);
    this.selectedMoodTitle.set(null);
    this.searchRequest$.next({ q, type: this.searchType() });
  }

  clearSearch() {
    this.searchQuery.set('');
    this.isSearching.set(false);
    this.searchLoading.set(false);
    this.searchSuggestions.set([]);
    this.searchResults.set([]);
    this.searchAlbumResults.set([]);
    this.searchArtistResults.set([]);
    this.showSuggestions.set(false);
  }

  setSearchType(type: SearchType) {
    this.searchType.set(type);
    if (this.isSearching() && this.searchQuery()) {
      this.performSearch();
    }
  }

  // --- ITEM INTERACTIONS ---
  handleDashboardItemClick(item: DashboardItem, section?: DashboardSection) {
    if (item.type === 'song') {
      if (this.player.currentSong()?.id === item.id) {
        this.player.togglePlay();
        return;
      }
      // Queue the rest of the shelf so Next/autoplay continue naturally (like real music apps).
      const songs = section ? this.sectionSongs(section) : [];
      this.player.playSong(this.itemToSong(item), songs.length > 1 ? songs : undefined);
    } else if (item.type === 'playlist') {
      this.openAlbum(item.id);
    } else if (item.type === 'artist') {
      this.openArtist(item.id);
    } else if (item.type === 'album') {
      this.openAlbum(item.id);
    } else if (item.type === 'mood') {
      this.openMood(item.id, item.title);
    }
  }

  openArtist(channelId: string) {
    this.clearDetailView();
    this.detailLoading.set(true);
    this.showSuggestions.set(false);
    this.scrollMainToTop();
    this.detailRequest = this.api.getArtist(channelId).subscribe(artist => {
      this.isSearching.set(false);
      this.selectedArtist.set(artist);
      this.detailLoading.set(false);
      this.scrollMainToTop();
    });
  }

  openAlbum(browseId: string) {
    this.clearDetailView();
    this.detailLoading.set(true);
    this.showSuggestions.set(false);
    this.scrollMainToTop();
    this.detailRequest = this.api.getAlbum(browseId).subscribe(album => {
      this.isSearching.set(false);
      this.selectedAlbum.set(album);
      this.detailLoading.set(false);
      this.scrollMainToTop();
    });
  }

  private scrollMainToTop() {
    this.host.nativeElement.querySelector('.app-main')?.scrollTo({ top: 0 });
    if (typeof window !== 'undefined') window.scrollTo({ top: 0 });
  }

  openMood(params: string, title: string) {
    this.clearDetailView();
    this.detailLoading.set(true);
    this.selectedMoodTitle.set(title);
    this.moodPlaylists.set([]);
    this.scrollMainToTop();
    this.detailRequest = this.api.getMoodPlaylists(params).subscribe(items => {
      this.moodPlaylists.set(items);
      this.detailLoading.set(false);
    });
  }

  // --- PLAYBACK HELPERS ---
  playSongNow(song: Song, queueList?: Song[]) {
    if (this.player.currentSong()?.id === song.id) {
      this.player.togglePlay();
      return;
    }
    this.player.playSong(song, queueList);
  }

  playAllSongs(songs: Song[]) {
    if (songs && songs.length > 0) {
      this.player.playSong(songs[0], songs);
      this.showToast(`Playing ${songs.length} tracks`);
    }
  }

  playPlaylist(playlist: UserPlaylist) {
    const songs = playlist.items?.map(i => i.song) || [];
    if (songs.length > 0) {
      this.playAllSongs(songs);
    } else {
      this.showToast('This playlist is empty.');
    }
  }

  toggleLike(song: Song) {
    const isLiked = this.storage.isSongLiked(song.id);
    this.storage.toggleLikedSong(song);
    this.showToast(isLiked ? 'Removed from Liked Songs' : 'Added to Liked Songs ❤️');
  }

  // --- DEVICE DOWNLOAD ---
  downloadSong(song: Song) {
    if (this.storage.isDownloaded(song.id)) {
      this.showToast(`"${song.title}" is already available offline`);
      return;
    }
    this.showToast(`Downloading "${song.title}"…`);
    this.api.downloadAudioBlob(song.id).subscribe({
      next: (blob) => {
        if (!blob || blob.size < 10_000 || blob.type.includes('json')) {
          this.showToast('Download failed: the track is unavailable right now.');
          return;
        }
        // Saved to the browser's offline library (IndexedDB) so it plays without network.
        this.storage.saveOfflineSong(song, blob)
          .then(() => this.showToast(`"${song.title}" is now available offline 📥`))
          .catch(() => this.showToast('Not enough browser storage to save this track.'));
      },
      error: (err) => {
        console.error('Download error:', err);
        this.showToast('Download failed. Please check network.');
      }
    });
  }

  downloadForOffline(song: Song) {
    this.downloadSong(song);
  }

  // --- ADD TO PLAYLIST MODAL ---
  openAddToPlaylist(song: Song) {
    this.songToAddToPlaylist.set(song);
    this.showAddToPlaylistModal.set(true);
  }

  addSongToSelectedPlaylist(playlist: UserPlaylist) {
    const song = this.songToAddToPlaylist();
    if (song) {
      if (playlist.items?.some(i => i.song_id === song.id)) {
        this.showAddToPlaylistModal.set(false);
        this.showToast(`"${song.title}" is already in ${playlist.name}`);
        return;
      }
      this.api.addSongToPlaylist(playlist.id, song).subscribe({
        next: () => {
          this.showAddToPlaylistModal.set(false);
          this.songToAddToPlaylist.set(null);
          this.storage.loadPlaylists();
          this.showToast(`Added "${song.title}" to ${playlist.name}! 📁`);
        },
        error: () => {
          this.showToast('Failed to add to playlist');
        }
      });
    }
  }

  // --- CUSTOM PLAYLIST CREATOR & MANAGEMENT ---
  createPlaylist() {
    const name = this.newPlaylistName().trim();
    if (name) {
      // If we got here from "Add to Playlist", drop the pending song into the new playlist.
      const pending = this.songToAddToPlaylist();
      this.storage.createPlaylist(name, '', (pl) => {
        if (pending) {
          this.api.addSongToPlaylist(pl.id, pending).subscribe(() => {
            this.storage.loadPlaylists();
            this.showToast(`Added "${pending.title}" to ${pl.name}`);
          });
          this.songToAddToPlaylist.set(null);
        }
      });
      this.newPlaylistName.set('');
      this.showNewPlaylistModal.set(false);
      this.showToast(`Playlist "${name}" created! 📁`);
    }
  }

  deletePlaylist(playlist: UserPlaylist, event?: Event) {
    if (event) {
      event.stopPropagation();
    }
    const confirmed = confirm(`Delete the playlist "${playlist.name}"? This can't be undone.`);
    if (confirmed) {
      if (this.selectedPlaylistId() === playlist.id) this.selectedPlaylistId.set(null);
      this.storage.deletePlaylist(playlist.id);
      this.showToast(`Playlist "${playlist.name}" deleted 🗑`);
    }
  }

  removeSongFromPlaylist(playlist: UserPlaylist, song: Song, event?: Event) {
    if (event) {
      event.stopPropagation();
    }
    this.storage.removeSongFromPlaylist(playlist.id, song.id);
    this.showToast(`Removed "${song.title}" from ${playlist.name}`);
  }

  toggleSheet(sheet: 'lyrics' | 'queue' | 'related' | 'options') {
    if (this.activePlayerSheet() === sheet) {
      this.activePlayerSheet.set(null);
    } else {
      this.activePlayerSheet.set(sheet);
    }
  }

  // --- AI / ML PIPELINE & ANALYTICS ---
  loadMLAnalytics() {
    this.mlLoading.set(true);
    this.api.getMLMetrics().subscribe({
      next: (runs) => {
        this.mlRuns.set(runs);
        this.mlLoading.set(false);
      },
      error: () => {
        this.mlLoading.set(false);
      }
    });
  }

  triggerMLPipeline() {
    this.mlTriggering.set(true);
    this.showToast('🚀 Running AI Pipeline & generating personalized recommendations...');
    this.api.triggerMLJob().subscribe({
      next: () => {
        setTimeout(() => {
          this.mlTriggering.set(false);
          this.loadMLAnalytics();
          this.loadDashboard();
          this.showToast('✨ AI Analysis complete! Recommendations updated.');
        }, 2000);
      },
      error: () => {
        this.mlTriggering.set(false);
        this.showToast('AI pipeline trigger failed. Check server logs.');
      }
    });
  }

  loadServicesHealth() {
    this.api.getServicesHealth().subscribe({
      next: (services) => this.servicesHealth.set(services),
      error: () => this.servicesHealth.set([])
    });
  }

  formatTimestamp(timestamp: number): string {
    if (!timestamp) return '--';
    const date = new Date(timestamp * 1000);
    return date.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  }

  // --- TELEMETRY ---
  loadTelemetry() {
    this.api.getServerTelemetry().subscribe(telem => {
      this.telemetry.set(telem);
    });
  }

  copySSHCommand() {
    navigator.clipboard.writeText('ssh pavankumarpotta@192.168.1.151');
    this.showToast('Copied SSH Command to Clipboard 📋');
  }

  formatTime(seconds: number): string {
    seconds = Number(seconds);
    if (!isFinite(seconds) || seconds < 0) return '0:00';
    const hrs = Math.floor(seconds / 3600);
    const mins = Math.floor((seconds % 3600) / 60);
    const secs = Math.floor(seconds % 60);
    const ss = `${secs < 10 ? '0' : ''}${secs}`;
    return hrs > 0 ? `${hrs}:${mins < 10 ? '0' : ''}${mins}:${ss}` : `${mins}:${ss}`;
  }

  // --- CHAT & SOCIAL HANDLERS ---
  openChatTab(friend?: ChatUser) {
    this.selectedTab.set('chat');
    if (friend) {
      this.chat.selectFriend(friend);
    }
  }

  selectChatFriend(friend: ChatUser) {
    this.chat.selectFriend(friend);
  }

  sendChatMessage() {
    const active = this.chat.activeFriend();
    const text = this.chatMessageDraft().trim();
    if (!active || !text) return;

    this.chat.sendMessage(active.id, text, 'text');
    this.chatMessageDraft.set('');
  }

  shareCurrentSongInChat() {
    const active = this.chat.activeFriend();
    const current = this.player.currentSong();
    if (!active) {
      this.showToast('Please select a friend to chat with first');
      return;
    }
    if (!current) {
      this.showToast('No song is currently playing to share');
      return;
    }

    this.chat.shareSongWithFriend(active.id, current);
    this.showToast(`Shared "${current.title}" with ${active.username} 🎶`);
  }

  playSharedSong(song: Song) {
    this.player.playSong(song);
    this.showToast(`Playing "${song.title}" ▶`);
  }

  parseSharedSong(content: string): Song | null {
    if (!content) return null;
    try {
      if (content.trim().startsWith('{') && content.trim().endsWith('}')) {
        const parsed = JSON.parse(content);
        if (parsed.id && parsed.title) {
          return {
            id: parsed.id,
            title: parsed.title,
            artist: parsed.artist || 'Unknown Artist',
            cover_art_url: parsed.cover_art_url || null,
            duration_ms: parsed.duration_ms || 0
          };
        }
      }
    } catch (_) {}
    return null;
  }

  formatChatTime(timestamp: number): string {
    if (!timestamp) return '';
    const date = new Date(timestamp * 1000);
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  onChatSearchInput(query: string) {
    this.chatSearchQuery.set(query);
    this.chat.searchUsers(query);
  }

  sendFriendRequestToUser(user: ChatUser) {
    this.chat.sendFriendRequest(user.id, () => {
      this.showToast(`Friend request sent to ${user.username} 📨`);
    });
  }

  declinePendingFriendRequest(req: Friendship) {
    this.chat.declineFriendRequest(req.friend.id, () => {
      this.showToast(`Declined ${req.friend.username}'s request`);
    });
  }

  acceptPendingFriendRequest(req: Friendship) {
    this.chat.acceptFriendRequest(req.friend.id, () => {
      this.showToast(`Accepted ${req.friend.username}'s friend request! 🎉`);
    });
  }
}
