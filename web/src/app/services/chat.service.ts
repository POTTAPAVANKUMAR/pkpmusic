import { Injectable, signal, computed, effect } from '@angular/core';
import { ApiService } from './api.service';
import { AuthService } from './auth.service';
import { ChatUser, Friendship, ChatMessage, Song } from '../models/music.model';

@Injectable({
  providedIn: 'root'
})
export class ChatService {
  private socket: WebSocket | null = null;
  private reconnectTimeout: any = null;
  private heartbeat: any = null;
  private reconnectAttempts = 0;
  /** Messages typed while the socket was down; flushed on reconnect. */
  private outbox: string[] = [];
  /** Last server-side error for the composer (e.g. "You can only message friends"). */
  lastError = signal<string | null>(null);

  // Reactive signals
  friends = signal<Friendship[]>([]);
  pendingRequests = signal<Friendship[]>([]);
  searchResults = signal<ChatUser[]>([]);
  availableUsers = signal<ChatUser[]>([]);
  activeFriend = signal<ChatUser | null>(null);
  
  // friendId -> ChatMessage[]
  messages = signal<Record<number, ChatMessage[]>>({});
  unreadCounts = signal<Record<number, number>>({});
  
  isWsConnected = signal<boolean>(false);
  isLoadingHistory = signal<boolean>(false);
  isSearchingUsers = signal<boolean>(false);

  // Total unread messages across all friends + pending requests
  totalUnread = computed(() => {
    const unreadMap = this.unreadCounts();
    const sum = Object.values(unreadMap).reduce((acc, curr) => acc + curr, 0);
    return sum + this.pendingRequests().length;
  });

  constructor(
    private api: ApiService,
    private auth: AuthService
  ) {
    // Reconnect / disconnect WebSocket when auth state changes
    effect(() => {
      const token = this.auth.token();
      if (token) {
        this.initChatSession();
      } else {
        this.disconnectWebSocket();
        this.resetState();
      }
    });

    if (typeof window !== 'undefined') {
      // Reconnect immediately when the network or the tab comes back instead of waiting for backoff.
      const wake = () => {
        if (this.auth.isAuthenticated() && (!this.socket || this.socket.readyState > WebSocket.OPEN)) {
          this.reconnectAttempts = 0;
          this.connectWebSocket();
        }
      };
      window.addEventListener('online', wake);
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') wake();
      });
    }
  }

  private resetState() {
    this.friends.set([]);
    this.pendingRequests.set([]);
    this.searchResults.set([]);
    this.availableUsers.set([]);
    this.activeFriend.set(null);
    this.messages.set({});
    this.unreadCounts.set({});
    this.outbox = [];
  }

  // --- SESSION INITIALIZATION ---
  initChatSession() {
    this.loadFriends();
    this.loadPendingRequests();
    this.loadDiscoverUsers();
    this.connectWebSocket();
  }

  // --- WEBSOCKET CONNECTION & MESSAGING ---
  connectWebSocket() {
    const token = this.auth.token();
    if (!token) return;

    if (this.socket && (this.socket.readyState === WebSocket.OPEN || this.socket.readyState === WebSocket.CONNECTING)) {
      return;
    }

    try {
      const wsProto = this.api.baseUrl.startsWith('https') ? 'wss://' : 'ws://';
      const hostPart = this.api.baseUrl.replace(/^https?:\/\//, '');
      const wsUrl = `${wsProto}${hostPart}/ws/chat?token=${encodeURIComponent(token)}`;

      this.socket = new WebSocket(wsUrl);

      this.socket.onopen = () => {
        this.isWsConnected.set(true);
        this.reconnectAttempts = 0;
        this.startHeartbeat();
        const pending = this.outbox.splice(0);
        pending.forEach(p => this.socket?.send(p));
      };

      this.socket.onmessage = (event) => {
        try {
          const raw = JSON.parse(event.data);
          if (raw?.type === 'pong') return;
          if (raw?.type === 'error') {
            this.lastError.set(raw.detail || 'Message could not be sent');
            setTimeout(() => this.lastError.set(null), 4000);
            return;
          }
          if (!raw?.sender_id || typeof raw.content !== 'string') return;
          const msg: ChatMessage = {
            id: raw.id || Date.now(),
            sender_id: raw.sender_id,
            receiver_id: raw.receiver_id,
            content: raw.content,
            message_type: raw.message_type || 'text',
            timestamp: raw.timestamp || Date.now() / 1000
          };
          this.handleIncomingMessage(msg);
        } catch (e) {
          console.error('Failed to parse incoming WebSocket message:', e);
        }
      };

      this.socket.onclose = (ev) => {
        this.isWsConnected.set(false);
        this.stopHeartbeat();
        // 1008 = policy violation (bad/expired token): don't hammer the server.
        if (ev.code !== 1008) this.scheduleReconnect();
      };

      this.socket.onerror = (err) => {
        console.error('WebSocket encountered an error:', err);
        this.isWsConnected.set(false);
      };
    } catch (err) {
      console.error('Error establishing WebSocket connection:', err);
      this.scheduleReconnect();
    }
  }

  disconnectWebSocket() {
    if (this.reconnectTimeout) {
      clearTimeout(this.reconnectTimeout);
      this.reconnectTimeout = null;
    }
    this.stopHeartbeat();
    if (this.socket) {
      const s = this.socket;
      this.socket = null;
      s.onclose = null;
      s.close();
    }
    this.isWsConnected.set(false);
  }

  private startHeartbeat() {
    this.stopHeartbeat();
    // Cloudflare drops idle WebSockets after ~100 s; ping well inside that.
    this.heartbeat = setInterval(() => {
      if (this.socket?.readyState === WebSocket.OPEN) {
        this.socket.send(JSON.stringify({ type: 'ping' }));
      }
    }, 30000);
  }

  private stopHeartbeat() {
    if (this.heartbeat) {
      clearInterval(this.heartbeat);
      this.heartbeat = null;
    }
  }

  private scheduleReconnect() {
    if (this.reconnectTimeout) return;
    // Exponential backoff with jitter, capped at 30 s; never gives up while signed in.
    const base = Math.min(1000 * Math.pow(1.6, this.reconnectAttempts), 30000);
    const delay = base / 2 + Math.random() * base / 2;
    this.reconnectAttempts++;
    this.reconnectTimeout = setTimeout(() => {
      this.reconnectTimeout = null;
      if (this.auth.isAuthenticated()) {
        this.connectWebSocket();
      }
    }, delay);
  }

  private handleIncomingMessage(msg: ChatMessage) {
    const myId = this.auth.currentUser()?.id;
    // Determine the partner (friend) id for this message. If our profile hasn't loaded yet,
    // infer it from the friends list rather than filing the message under ourselves.
    let partnerId: number;
    if (myId !== undefined) {
      partnerId = msg.sender_id === myId ? msg.receiver_id : msg.sender_id;
    } else {
      const friendIds = new Set(this.friends().map(f => f.friend.id));
      partnerId = friendIds.has(msg.sender_id) ? msg.sender_id : msg.receiver_id;
    }

    // Append to messages signal
    const curMap = { ...this.messages() };
    const curList = curMap[partnerId] ? [...curMap[partnerId]] : [];

    // Avoid duplicate message IDs
    if (!curList.some(m => m.id === msg.id && m.id > 0)) {
      curList.push(msg);
      curMap[partnerId] = curList;
      this.messages.set(curMap);
    }

    // Increment unread count if not currently chatting with this partner
    const active = this.activeFriend();
    if (!active || active.id !== partnerId) {
      if (msg.sender_id !== myId) {
        const unread = { ...this.unreadCounts() };
        unread[partnerId] = (unread[partnerId] || 0) + 1;
        this.unreadCounts.set(unread);
      }
    }
  }

  sendMessage(receiverId: number, content: string, messageType: string = 'text') {
    if (!content.trim()) return;

    const payload = {
      receiver_id: receiverId,
      content: content.trim(),
      message_type: messageType
    };

    const data = JSON.stringify(payload);
    if (this.socket && this.socket.readyState === WebSocket.OPEN) {
      this.socket.send(data);
    } else {
      // Queue it and (re)connect; the outbox flushes on open so nothing is silently dropped.
      this.outbox.push(data);
      this.reconnectAttempts = 0;
      this.connectWebSocket();
    }
  }

  shareSongWithFriend(receiverId: number, song: Song) {
    // Encodes rich song metadata into JSON string for high-fidelity chat playback
    const songPayload = JSON.stringify({
      id: song.id,
      title: song.title,
      artist: song.artist,
      cover_art_url: song.cover_art_url || null,
      duration_ms: song.duration_ms || 0
    });
    this.sendMessage(receiverId, songPayload, 'song_share');
  }

  // --- FRIEND & SOCIAL MANAGEMENT ---
  selectFriend(friend: ChatUser) {
    this.activeFriend.set(friend);
    
    // Clear unread for this friend
    const unread = { ...this.unreadCounts() };
    delete unread[friend.id];
    this.unreadCounts.set(unread);

    // Load history if not loaded yet
    this.loadChatHistory(friend.id);
  }

  loadFriends() {
    this.api.getFriends().subscribe({
      next: (list) => this.friends.set(list),
      error: (err) => console.error('Error fetching friends:', err)
    });
  }

  loadPendingRequests() {
    this.api.getPendingRequests().subscribe({
      next: (list) => this.pendingRequests.set(list),
      error: (err) => console.error('Error fetching pending requests:', err)
    });
  }

  loadDiscoverUsers() {
    this.api.getAllUsers().subscribe({
      next: (list) => this.availableUsers.set(list),
      error: () => this.availableUsers.set([])
    });
  }

  searchUsers(query: string) {
    const clean = query.trim();
    if (clean.length < 2) {
      this.searchResults.set([]);
      return;
    }
    this.isSearchingUsers.set(true);
    this.api.searchUsers(clean).subscribe({
      next: (results) => {
        this.searchResults.set(results);
        this.isSearchingUsers.set(false);
      },
      error: () => {
        this.searchResults.set([]);
        this.isSearchingUsers.set(false);
      }
    });
  }

  sendFriendRequest(friendId: number, callback?: () => void) {
    this.api.sendFriendRequest(friendId).subscribe({
      next: () => {
        this.loadPendingRequests();
        this.loadFriends();
        callback?.();
      },
      error: (err) => console.error('Error sending friend request:', err)
    });
  }

  declineFriendRequest(friendId: number, callback?: () => void) {
    this.pendingRequests.set(this.pendingRequests().filter(r => r.friend.id !== friendId));
    this.api.declineFriendRequest(friendId).subscribe({
      next: () => callback?.(),
      error: () => this.loadPendingRequests()
    });
  }

  acceptFriendRequest(friendId: number, callback?: () => void) {
    this.api.acceptFriendRequest(friendId).subscribe({
      next: () => {
        this.loadFriends();
        this.loadPendingRequests();
        callback?.();
      },
      error: (err) => console.error('Error accepting friend request:', err)
    });
  }

  loadChatHistory(friendId: number) {
    this.isLoadingHistory.set(true);
    this.api.getChatHistory(friendId).subscribe({
      next: (rawHistory) => {
        // Reverse descending backend order so oldest is at top, latest at bottom
        const chronological = [...rawHistory].reverse();
        const curMap = { ...this.messages() };
        curMap[friendId] = chronological;
        this.messages.set(curMap);
        this.isLoadingHistory.set(false);
      },
      error: () => {
        this.isLoadingHistory.set(false);
      }
    });
  }
}
