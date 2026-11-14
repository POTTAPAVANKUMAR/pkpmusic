import Foundation
import Combine
#if os(iOS)
import UIKit
#endif

class ChatManager: ObservableObject {
    static let shared = ChatManager()
    
    @Published var friends: [Friendship] = []
    @Published var pendingRequests: [Friendship] = []
    @Published var searchResults: [ChatUser] = []
    @Published var availableUsers: [ChatUser] = []
    /// Last error reported by the server over the socket (`{"type":"error"}`) or a local send check.
    @Published var lastError: String? = nil
    
    /// Server limit for a single text message.
    static let maxMessageLength = 4000
    
    
    // friendId -> list of messages
    @Published var messages: [Int: [ChatMessage]] = [:]
    
    private var webSocketTask: URLSessionWebSocketTask?
    private var cancellables = Set<AnyCancellable>()
    
    /// One shared session for all sockets (a new URLSession per connect was never invalidated).
    private let wsSession = URLSession(configuration: .default)
    private var socketToken: String?
    private var shouldStayConnected = false
    private var reconnectAttempts = 0
    private var reconnectWorkItem: DispatchWorkItem?
    private var pingTimer: Timer?
    
    var baseURL: String { NetworkManager.shared.baseURL }
    
    init() {
        #if os(iOS)
        // Sockets die while the app is suspended; reconnect right away on return.
        NotificationCenter.default.addObserver(forName: UIApplication.willEnterForegroundNotification, object: nil, queue: .main) { [weak self] _ in
            guard let self = self, self.shouldStayConnected else { return }
            self.reconnectAttempts = 0
            self.openSocket()
        }
        #endif
    }
    var wsURL: String {
        baseURL.replacingOccurrences(of: "http://", with: "ws://")
               .replacingOccurrences(of: "https://", with: "wss://") + "/ws/chat"
    }
    
    // Start WebSocket Connection (idempotent: an existing live socket for the same token is kept).
    func connectWebSocket(token: String) {
        DispatchQueue.main.async {
            if self.webSocketTask != nil && self.socketToken == token && self.shouldStayConnected { return }
            self.socketToken = token
            self.shouldStayConnected = true
            self.reconnectAttempts = 0
            self.openSocket()
        }
    }
    
    private func openSocket() {
        reconnectWorkItem?.cancel()
        reconnectWorkItem = nil
        webSocketTask?.cancel(with: .goingAway, reason: nil)
        
        guard shouldStayConnected, let token = socketToken,
              let encoded = token.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed),
              let url = URL(string: "\(wsURL)?token=\(encoded)") else { return }
        
        let task = wsSession.webSocketTask(with: url)
        webSocketTask = task
        task.resume()
        receiveMessage(on: task)
        startPing()
    }
    
    func disconnectWebSocket() {
        DispatchQueue.main.async {
            self.shouldStayConnected = false
            self.reconnectWorkItem?.cancel()
            self.reconnectWorkItem = nil
            self.pingTimer?.invalidate()
            self.pingTimer = nil
            self.webSocketTask?.cancel(with: .goingAway, reason: nil)
            self.webSocketTask = nil
        }
    }
    
    /// Disconnects and drops all per-user chat state (logout).
    func reset() {
        disconnectWebSocket()
        DispatchQueue.main.async {
            self.socketToken = nil
            self.friends = []
            self.pendingRequests = []
            self.searchResults = []
            self.availableUsers = []
            self.messages = [:]
        }
    }
    
    /// Keeps the connection alive through proxies (Cloudflare drops idle sockets after ~100s).
    private func startPing() {
        pingTimer?.invalidate()
        pingTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            // App-level ping (server answers {"type":"pong"}) — keeps Cloudflare from idling us out.
            self?.webSocketTask?.send(.string(#"{"type":"ping"}"#)) { _ in }
        }
    }
    
    private func scheduleReconnect() {
        guard shouldStayConnected else { return }
        pingTimer?.invalidate()
        pingTimer = nil
        webSocketTask = nil
        reconnectAttempts += 1
        let delay = min(30.0, pow(2.0, Double(min(reconnectAttempts, 5)))) // 2,4,8,16,30s
        let work = DispatchWorkItem { [weak self] in self?.openSocket() }
        reconnectWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }
    
    // Listen for incoming WS messages
    private func receiveMessage(on task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self = self, task === self.webSocketTask else { return } // stale socket
                switch result {
                case .failure(let error):
                    print("WebSocket receive error: \(error)")
                    self.scheduleReconnect()
                case .success(let message):
                    self.reconnectAttempts = 0
                    switch message {
                    case .string(let text):
                        self.handleIncomingText(text)
                    case .data(let data):
                        print("Received binary data: \(data)")
                    @unknown default:
                        break
                    }
                    self.receiveMessage(on: task)
                }
            }
        }
    }
    
    private func handleIncomingText(_ text: String) {
        guard let data = text.data(using: .utf8) else { return }
        // Control frames: {"type":"pong"} / {"type":"error","detail":"..."}.
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let type = obj["type"] as? String {
            switch type {
            case "pong":
                return
            case "error":
                let detail = obj["detail"] as? String ?? "Message could not be sent."
                DispatchQueue.main.async { self.lastError = detail }
                return
            default:
                if obj["sender_id"] == nil { return } // unknown control frame
            }
        }
        do {
            let decoder = JSONDecoder()
            let msg = try decoder.decode(ChatMessage.self, from: data)
            
            DispatchQueue.main.async {
                // If I am the sender, the other person is the friend (receiverId). If I am the receiver, the other person is the sender.
                // We need to figure out which chat room this belongs to.
                // Actually, the sender might be us (echo), or someone else.
                // We don't have our own userId easily accessible here unless passed.
                // Let's assume AuthManager has userId, but for now we'll just use senderId or receiverId depending on which is not us.
                // Wait, if we send a message, we get an echo where senderId == ourId.
                // We can just append the message to both possible keys and use the one that exists, or better, pass our own user_id when initializing.
                
                // We'll let ChatDetailView handle the logic by fetching the history first.
                // For now, let's just trigger a notification or refresh.
                NotificationCenter.default.post(name: NSNotification.Name("NewChatMessage"), object: msg)
            }
        } catch {
            print("Failed to decode message: \(error)")
        }
    }
    
    func sendMessage(receiverId: Int, content: String, messageType: String = "text") {
        let trimmed = content.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        guard content.count <= Self.maxMessageLength else {
            lastError = "Messages can be at most \(Self.maxMessageLength) characters."
            return
        }
        guard let task = webSocketTask else {
            lastError = "Not connected to chat. Reconnecting…"
            if shouldStayConnected { openSocket() }
            return
        }
        let payload: [String: Any] = [
            "receiver_id": receiverId,
            "content": content,
            "message_type": messageType
        ]
        
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let stringData = String(data: data, encoding: .utf8) else { return }
        
        let message = URLSessionWebSocketTask.Message.string(stringData)
        task.send(message) { [weak self] error in
            if let error = error {
                print("WebSocket send error: \(error)")
                DispatchQueue.main.async { self?.lastError = "Message not sent. Check your connection." }
            }
        }
    }
    
    // REST API Calls
    
    func fetchFriends(token: String) {
        guard let url = URL(string: "\(baseURL)/social/friends") else { return }
        var request = URLRequest(url: url)
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let data = data {
                let decoder = JSONDecoder()
                if let decoded = try? decoder.decode([Friendship].self, from: data) {
                    DispatchQueue.main.async {
                        self.friends = decoded
                    }
                }
            }
        }.resume()
    }
    
    func fetchAllUsers(token: String) {
        guard let url = URL(string: "\(baseURL)/social/users") else { return }
        var request = URLRequest(url: url)
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let data = data {
                let decoder = JSONDecoder()
                if let decoded = try? decoder.decode([ChatUser].self, from: data) {
                    DispatchQueue.main.async {
                        self.availableUsers = decoded
                    }
                }
            }
        }.resume()
    }
    
    func fetchPendingRequests(token: String) {
        guard let url = URL(string: "\(baseURL)/social/requests") else { return }
        var request = URLRequest(url: url)
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let data = data {
                let decoder = JSONDecoder()
                if let decoded = try? decoder.decode([Friendship].self, from: data) {
                    DispatchQueue.main.async {
                        self.pendingRequests = decoded
                    }
                }
            }
        }.resume()
    }
    
    func searchUsers(query: String, token: String) {
        guard let encoded = query.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed),
              let url = URL(string: "\(baseURL)/social/search?q=\(encoded)") else { return }
        var request = URLRequest(url: url)
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let data = data {
                let decoder = JSONDecoder()
                if let decoded = try? decoder.decode([ChatUser].self, from: data) {
                    DispatchQueue.main.async {
                        self.searchResults = decoded
                    }
                }
            }
        }.resume()
    }
    
    func sendRequest(friendId: Int, token: String) {
        guard let url = URL(string: "\(baseURL)/social/request") else { return }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.addValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["friend_id": friendId])
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            // Refresh pending requests or show toast
        }.resume()
    }
    
    func acceptRequest(friendId: Int, token: String) {
        guard let url = URL(string: "\(baseURL)/social/accept") else { return }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.addValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["friend_id": friendId])
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async {
                self.fetchFriends(token: token)
                self.fetchPendingRequests(token: token)
            }
        }.resume()
    }
    
    func declineRequest(friendId: Int, token: String) {
        guard let url = URL(string: "\(baseURL)/social/decline") else { return }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.addValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["friend_id": friendId])
        
        // Optimistically hide it; the refresh below restores it if the call failed.
        pendingRequests.removeAll { $0.friend.id == friendId }
        URLSession.shared.dataTask(with: request) { _, _, _ in
            DispatchQueue.main.async {
                self.fetchPendingRequests(token: token)
            }
        }.resume()
    }
    
    func fetchChatHistory(friendId: Int, token: String) {
        guard let url = URL(string: "\(baseURL)/social/chat/\(friendId)") else { return }
        var request = URLRequest(url: url)
        request.addValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let data = data {
                let decoder = JSONDecoder()
                if let decoded = try? decoder.decode([ChatMessage].self, from: data) {
                    DispatchQueue.main.async {
                        // Reverse so oldest is first
                        self.messages[friendId] = decoded.reversed()
                    }
                }
            }
        }.resume()
    }
}
