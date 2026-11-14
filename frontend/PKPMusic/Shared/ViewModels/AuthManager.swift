import Foundation
import Combine

class AuthManager: ObservableObject {
    static let shared = AuthManager()

    @Published var isAuthenticated: Bool = false
    @Published var token: String? = nil
    @Published var currentUserProfilePicture: String? = nil
    @Published var currentUserName: String? = nil
    @Published var currentUserEmail: String? = nil
    /// From `GET /auth/me` (`is_admin`). Cached so admin-only UI doesn't flash on launch.
    @Published var isAdmin: Bool = false

    private let tokenKey = "pkp_music_auth_token"
    private let isAdminKey = "pkp_music_is_admin"
    private var isValidatingSession = false

    init() {
        self.token = UserDefaults.standard.string(forKey: tokenKey)
        self.isAuthenticated = (self.token != nil)
        self.isAdmin = self.isAuthenticated && UserDefaults.standard.bool(forKey: isAdminKey)
        if self.isAuthenticated {
            fetchMe()
        }
    }

    // MARK: - Request helpers

    /// Adds `Authorization: Bearer <token>` to the request when the user is logged in.
    func authorize(_ request: inout URLRequest) {
        if let token = token {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
    }

    /// Builds a request with the bearer token already attached.
    func authorizedRequest(url: URL, method: String = "GET", timeout: TimeInterval? = nil) -> URLRequest {
        var request = URLRequest(url: url)
        request.httpMethod = method
        if let timeout = timeout { request.timeoutInterval = timeout }
        authorize(&request)
        return request
    }

    /// Call with the response of any authenticated request. On a 401 the session is
    /// re-validated against `/auth/me`; if that also fails the user is logged out cleanly.
    /// Returns true when the response was a 401.
    @discardableResult
    func handleUnauthorized(_ response: URLResponse?) -> Bool {
        guard let http = response as? HTTPURLResponse, http.statusCode == 401 else { return false }
        DispatchQueue.main.async {
            guard self.isAuthenticated, !self.isValidatingSession else { return }
            self.isValidatingSession = true
            self.fetchMe()
        }
        return true
    }

    // MARK: - Session

    func login(token: String) {
        let apply = {
            self.token = token
            UserDefaults.standard.set(token, forKey: self.tokenKey)
            self.isAuthenticated = true
            self.fetchMe()
        }
        if Thread.isMainThread { apply() } else { DispatchQueue.main.async(execute: apply) }
    }

    func fetchMe() {
        let baseURL = NetworkManager.shared.baseURL
        guard let url = URL(string: "\(baseURL)/auth/me"), let sentToken = token else {
            isValidatingSession = false
            return
        }
        var request = URLRequest(url: url)
        request.setValue("Bearer \(sentToken)", forHTTPHeaderField: "Authorization")

        URLSession.shared.dataTask(with: request) { [weak self] data, response, error in
            let status = (response as? HTTPURLResponse)?.statusCode
            let dict = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isValidatingSession = false
                // Ignore responses for a token that has since been replaced/cleared.
                guard self.token == sentToken else { return }

                if status == 401 {
                    print("Session expired — logging out")
                    self.logout()
                    return
                }
                guard status == 200, let dict = dict else { return } // offline etc.: keep the session
                self.currentUserProfilePicture = dict["profile_picture_url"] as? String
                self.currentUserName = dict["username"] as? String ?? dict["name"] as? String
                self.currentUserEmail = dict["email"] as? String
                let admin = (dict["is_admin"] as? Bool) ?? false
                self.isAdmin = admin
                UserDefaults.standard.set(admin, forKey: self.isAdminKey)
            }
        }.resume()
    }

    func logout() {
        let apply = {
            self.token = nil
            UserDefaults.standard.removeObject(forKey: self.tokenKey)
            UserDefaults.standard.removeObject(forKey: self.isAdminKey)
            self.isAuthenticated = false
            self.isAdmin = false
            self.currentUserProfilePicture = nil
            self.currentUserName = nil
            self.currentUserEmail = nil

            // Tear down per-user state so the next account starts clean.
            ChatManager.shared.reset()
            NetworkManager.shared.clearUserData()
            AudioPlayerManager.shared.stop()
        }
        if Thread.isMainThread { apply() } else { DispatchQueue.main.async(execute: apply) }
    }
}
