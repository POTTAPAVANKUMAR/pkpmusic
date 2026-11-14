import { Injectable, signal, computed } from '@angular/core';
import { HttpErrorResponse } from '@angular/common/http';
import { ApiService } from './api.service';
import { User } from '../models/music.model';
import { UNAUTHORIZED_EVENT } from './auth.interceptor';

const TOKEN_KEY = 'pkp_auth_token';
const USER_KEY = 'pkp_auth_user';

@Injectable({
  providedIn: 'root'
})
export class AuthService {
  private tokenSignal = signal<string | null>(this.read(TOKEN_KEY));
  // Cached profile so the UI renders instantly (and offline) before /auth/me returns.
  private userSignal = signal<User | null>(this.readUser());

  token = this.tokenSignal.asReadonly();
  currentUser = this.userSignal.asReadonly();
  isAuthenticated = computed(() => !!this.tokenSignal());
  isAdmin = computed(() => !!this.userSignal()?.is_admin);

  constructor(private api: ApiService) {
    if (this.tokenSignal()) {
      this.loadCurrentUser();
    }
    if (typeof window !== 'undefined') {
      window.addEventListener(UNAUTHORIZED_EVENT, () => {
        if (this.tokenSignal()) this.logout();
      });
    }
  }

  loadCurrentUser() {
    this.api.getMe().subscribe({
      next: (user) => this.setUser(user),
      error: (err: HttpErrorResponse) => {
        // Only an explicit 401 means the session is gone; network errors keep the user signed in.
        if (err?.status === 401) this.logout();
      }
    });
  }

  setSession(token: string, user?: User) {
    this.write(TOKEN_KEY, token);
    this.tokenSignal.set(token);
    if (user) {
      this.setUser(user);
    } else {
      this.loadCurrentUser();
    }
  }

  updateUser(patch: Partial<User>) {
    const cur = this.userSignal();
    if (cur) this.setUser({ ...cur, ...patch });
  }

  logout() {
    this.remove(TOKEN_KEY);
    this.remove(USER_KEY);
    this.tokenSignal.set(null);
    this.userSignal.set(null);
  }

  private setUser(user: User) {
    this.userSignal.set(user);
    // Don't persist base64 avatars (can be large); they're refetched on launch.
    const { profile_picture_url, ...rest } = user;
    const slim = profile_picture_url && profile_picture_url.length < 2048 ? user : rest;
    this.write(USER_KEY, JSON.stringify(slim));
  }

  private readUser(): User | null {
    try {
      const raw = this.read(USER_KEY);
      return raw && this.read(TOKEN_KEY) ? JSON.parse(raw) : null;
    } catch {
      return null;
    }
  }

  private read(key: string): string | null {
    try { return localStorage.getItem(key); } catch { return null; }
  }

  private write(key: string, value: string) {
    try { localStorage.setItem(key, value); } catch {}
  }

  private remove(key: string) {
    try { localStorage.removeItem(key); } catch {}
  }
}
