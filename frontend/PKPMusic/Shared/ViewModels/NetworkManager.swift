import Foundation

class NetworkManager: ObservableObject {
    static let shared = NetworkManager()
    
    // Cloudflare Tunnel URL for your Raspberry Pi
    let baseURL = "https://pkpmusic.pottapk.win" 
    
    @Published var songs: [Song] = []
    @Published var historySongs: [Song] = []
    @Published var isHistoryLoading: Bool = false
    @Published var searchResults: [Song] = []
    @Published var searchAlbumResults: [AlbumSearchResult] = []
    @Published var searchArtistResults: [ArtistSearchResult] = []
    @Published var favorites: [Song] = []
    @Published var playlists: [Playlist] = []
    @Published var dashboardSections: [DashboardSection] = []
    @Published var dashboardError: String?
    @Published var isLoading: Bool = false
    
    private func createRequest(for urlString: String, method: String = "GET") -> URLRequest? {
        guard let url = URL(string: urlString) else { return nil }
        var request = URLRequest(url: url)
        request.httpMethod = method
        AuthManager.shared.authorize(&request)
        return request
    }
    
    /// Latest query per search kind; responses for older queries are dropped so fast
    /// typing can't leave stale results on screen.
    private var latestSearchQuery: [String: String] = [:]
    
    /// Clears everything that belongs to the logged-in user (called on logout).
    func clearUserData() {
        songs = []
        historySongs = []
        favorites = []
        playlists = []
        dashboardSections = []
        dashboardError = nil
        searchResults = []
        searchAlbumResults = []
        searchArtistResults = []
    }
    
    func fetchDashboard() {
        guard let request = createRequest(for: "\(baseURL)/dashboard/") else { return }
        DispatchQueue.main.async { self.dashboardError = nil }
        URLSession.shared.dataTask(with: request) { data, response, error in
            if AuthManager.shared.handleUnauthorized(response) { return }
            // Without setting dashboardError the Home screen showed its spinner forever when offline.
            var failure: String?
            var sections: [DashboardSection]?
            if let error = error {
                print("Network error fetching dashboard: \(error.localizedDescription)")
                failure = "Couldn't load your music.\n\(error.localizedDescription)"
            } else if let status = (response as? HTTPURLResponse)?.statusCode, !(200..<300).contains(status) {
                failure = "Couldn't load your music (server error \(status))."
            } else if let data = data {
                do {
                    sections = try JSONDecoder().decode([DashboardSection].self, from: data)
                } catch {
                    print("Error decoding dashboard: \(error)")
                    failure = "Couldn't read the server response."
                }
            }
            DispatchQueue.main.async {
                if let sections = sections {
                    self.dashboardSections = sections
                    self.dashboardError = sections.isEmpty ? "Nothing here yet — play a few songs and pull to refresh." : nil
                } else if self.dashboardSections.isEmpty {
                    // Keep showing stale content if we already have some.
                    self.dashboardError = failure ?? "Couldn't load your music."
                }
            }
        }.resume()
    }
    
    func fetchHistory() {
        guard let request = createRequest(for: "\(baseURL)/history/") else { return }
        DispatchQueue.main.async { self.isHistoryLoading = true }
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async { self.isHistoryLoading = false }
            if AuthManager.shared.handleUnauthorized(response) { return }
            if let data = data {
                do {
                    struct HistoryItem: Codable {
                        let id: Int?
                        let song: Song
                        let played_at: String?
                    }
                    let decodedHistory = try JSONDecoder().decode([HistoryItem].self, from: data)
                    DispatchQueue.main.async {
                        self.historySongs = decodedHistory.map { $0.song }
                        self.songs = self.historySongs
                    }
                } catch {
                    print("Error decoding history: \(error)")
                }
            }
        }.resume()
    }
    
    func fetchSongs() {
        fetchHistory()
    }
    
    func fetchFavorites() {
        guard let request = createRequest(for: "\(baseURL)/favorites/") else { return }
        URLSession.shared.dataTask(with: request) { data, response, error in
            if AuthManager.shared.handleUnauthorized(response) { return }
            if let error = error {
                print("Network error fetching favorites: \(error.localizedDescription)")
                return
            }
            if let data = data {
                do {
                    struct FavoriteItem: Codable {
                        let song: Song
                    }
                    let decodedFavorites = try JSONDecoder().decode([FavoriteItem].self, from: data)
                    DispatchQueue.main.async {
                        let favSongs = decodedFavorites.map { $0.song }
                        self.favorites = favSongs
                    }
                } catch {
                    print("Error decoding favorites: \(error)")
                }
            }
        }.resume()
    }
    
    func fetchPlaylists() {
        guard let request = createRequest(for: "\(baseURL)/playlists/") else { return }
        URLSession.shared.dataTask(with: request) { data, response, error in
            if AuthManager.shared.handleUnauthorized(response) { return }
            if let data = data {
                do {
                    let decodedPlaylists = try JSONDecoder().decode([Playlist].self, from: data)
                    DispatchQueue.main.async {
                        self.playlists = decodedPlaylists
                    }
                } catch {
                    print("Error decoding playlists: \(error)")
                }
            }
        }.resume()
    }
    
    func createPlaylist(name: String) {
        guard var request = createRequest(for: "\(baseURL)/playlists/", method: "POST") else { return }
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let body: [String: Any] = ["name": name]
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if error == nil {
                self.fetchPlaylists()
            }
        }.resume()
    }
    
    func addSongToPlaylist(songId: String, playlistId: Int) {
        guard var request = createRequest(for: "\(baseURL)/playlists/\(playlistId)/items", method: "POST") else { return }
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let body: [String: Any] = ["song_id": songId, "position": 0]
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if error == nil {
                self.fetchPlaylists()
            }
        }.resume()
    }

    func deletePlaylist(playlistId: Int, completion: ((Bool) -> Void)? = nil) {
        guard let request = createRequest(for: "\(baseURL)/playlists/\(playlistId)", method: "DELETE") else {
            completion?(false)
            return
        }
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async {
                if let httpResp = response as? HTTPURLResponse, httpResp.statusCode == 200 {
                    self.playlists.removeAll(where: { $0.id == playlistId })
                    completion?(true)
                } else {
                    completion?(false)
                }
            }
        }.resume()
    }

    func removeSongFromPlaylist(songId: String, playlistId: Int, completion: ((Bool) -> Void)? = nil) {
        guard let request = createRequest(for: "\(baseURL)/playlists/\(playlistId)/items/\(songId)", method: "DELETE") else {
            completion?(false)
            return
        }
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async {
                if let httpResp = response as? HTTPURLResponse, httpResp.statusCode == 200 {
                    self.fetchPlaylists()
                    completion?(true)
                } else {
                    completion?(false)
                }
            }
        }.resume()
    }
    
    func searchYouTube(query: String) {
        guard let escapedQuery = query.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed),
              let request = createRequest(for: "\(baseURL)/search/yt?query=\(escapedQuery)") else { return }
              
        DispatchQueue.main.async { self.isLoading = true; self.latestSearchQuery["songs"] = query }
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async { self.isLoading = false }
            if let data = data {
                do {
                    let results = try JSONDecoder().decode([Song].self, from: data)
                    DispatchQueue.main.async {
                        guard self.latestSearchQuery["songs"] == query else { return }
                        self.searchResults = results
                    }
                } catch {
                    print("Error decoding search results: \(error)")
                }
            }
        }.resume()
    }

    func searchYouTubeAlbums(query: String) {
        guard let escapedQuery = query.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed),
              let request = createRequest(for: "\(baseURL)/search/yt/albums?query=\(escapedQuery)") else { return }
              
        DispatchQueue.main.async { self.isLoading = true; self.latestSearchQuery["albums"] = query }
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async { self.isLoading = false }
            if let data = data {
                do {
                    let results = try JSONDecoder().decode([AlbumSearchResult].self, from: data)
                    DispatchQueue.main.async {
                        guard self.latestSearchQuery["albums"] == query else { return }
                        self.searchAlbumResults = results
                    }
                } catch {
                    print("Error decoding album search results: \(error)")
                }
            }
        }.resume()
    }
    
    func searchYouTubeArtists(query: String) {
        guard let escapedQuery = query.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed),
              let request = createRequest(for: "\(baseURL)/search/yt/artists?query=\(escapedQuery)") else { return }
              
        DispatchQueue.main.async { self.isLoading = true; self.latestSearchQuery["artists"] = query }
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            DispatchQueue.main.async { self.isLoading = false }
            if let data = data {
                do {
                    let results = try JSONDecoder().decode([ArtistSearchResult].self, from: data)
                    DispatchQueue.main.async {
                        guard self.latestSearchQuery["artists"] == query else { return }
                        self.searchArtistResults = results
                    }
                } catch {
                    print("Error decoding artist search results: \(error)")
                }
            }
        }.resume()
    }
    
    func recordHistory(songId: String) {
        guard var request = createRequest(for: "\(baseURL)/history/", method: "POST") else { return }
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let formatter = ISO8601DateFormatter()
        let timestamp = formatter.string(from: Date())
        let body: [String: Any] = ["song_id": songId, "played_at": timestamp]
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        
        URLSession.shared.dataTask(with: request).resume()
    }
    
    func addToFavorites(songId: String) {
        guard var request = createRequest(for: "\(baseURL)/favorites/", method: "POST") else { return }
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let body: [String: Any] = ["song_id": songId]
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if error == nil {
                self.fetchFavorites()
            }
        }.resume()
    }
    
    func addBookmark(itemId: String, itemType: String, title: String, coverArtUrl: String?) {
        guard var request = createRequest(for: "\(baseURL)/bookmarks/", method: "POST") else { return }
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        var body: [String: Any] = [
            "item_id": itemId,
            "item_type": itemType,
            "title": title
        ]
        if let coverArtUrl = coverArtUrl {
            body["cover_art_url"] = coverArtUrl
        }
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if error == nil {
                self.fetchDashboard()
            }
        }.resume()
    }
    
    func getStreamURL(for songId: String, video: Bool = false, quality: String = "auto") -> URL? {
        return URL(string: "\(baseURL)/stream/yt/\(songId)?video=\(video)&quality=\(quality)")
    }
    
    /// Asks the backend to resolve and cache the stream URL for an upcoming track
    /// (`GET /stream/yt/{id}/prefetch`) so the next track starts faster.
    func prefetchStream(videoId: String) {
        guard let url = URL(string: "\(baseURL)/stream/yt/\(videoId)/prefetch") else { return }
        var request = URLRequest(url: url)
        request.timeoutInterval = 20
        
        let task = URLSession.shared.dataTask(with: request)
        task.priority = URLSessionTask.lowPriority
        task.resume()
    }
    
    func fetchSearchSuggestions(query: String, completion: @escaping ([String]) -> Void) {
        guard let encodedQuery = query.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed),
              let request = createRequest(for: "\(baseURL)/search/suggestions?query=\(encodedQuery)") else { return }
        
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data, let suggestions = try? JSONDecoder().decode([String].self, from: data) {
                DispatchQueue.main.async { completion(suggestions) }
            }
        }.resume()
    }
    
    func fetchLyrics(videoId: String, completion: @escaping (LyricsResponse?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/lyrics/\(videoId)") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data, let lyrics = try? JSONDecoder().decode(LyricsResponse.self, from: data) {
                DispatchQueue.main.async { completion(lyrics) }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func fetchArtist(channelId: String, completion: @escaping (ArtistDetail?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/artist/\(channelId)") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                do {
                    let artist = try JSONDecoder().decode(ArtistDetail.self, from: data)
                    DispatchQueue.main.async { completion(artist) }
                } catch {
                    print("Error decoding artist: \(error)")
                    DispatchQueue.main.async { completion(nil) }
                }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func fetchAlbum(browseId: String, completion: @escaping (AlbumDetail?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/album/\(browseId)") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                do {
                    let album = try JSONDecoder().decode(AlbumDetail.self, from: data)
                    DispatchQueue.main.async { completion(album) }
                } catch {
                    print("Error decoding album: \(error)")
                    DispatchQueue.main.async { completion(nil) }
                }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func resolveAlbumForSong(songId: String, completion: @escaping (String?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/songs/\(songId)/album") else {
            completion(nil)
            return
        }
        URLSession.shared.dataTask(with: request) { data, _, error in
            if let data = data {
                struct AlbumResolveResponse: Codable {
                    let album_id: String?
                    let album_name: String?
                }
                if let res = try? JSONDecoder().decode(AlbumResolveResponse.self, from: data), let albumId = res.album_id {
                    DispatchQueue.main.async { completion(albumId) }
                    return
                }
            }
            DispatchQueue.main.async { completion(nil) }
        }.resume()
    }
    
    func fetchMoodPlaylists(params: String, completion: @escaping ([DashboardItem]) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/moods/\(params)") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data, let items = try? JSONDecoder().decode([DashboardItem].self, from: data) {
                DispatchQueue.main.async { completion(items) }
            } else {
                DispatchQueue.main.async { completion([]) }
            }
        }.resume()
    }
    
    func uploadCSV(fileURL: URL, completion: @escaping (Bool) -> Void) {
        guard var request = createRequest(for: "\(baseURL)/playlists/import/csv", method: "POST") else {
            completion(false)
            return
        }
        
        let boundary = UUID().uuidString
        request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        
        guard let fileData = try? Data(contentsOf: fileURL) else {
            completion(false)
            return
        }
        
        var body = Data()
        body.append("--\(boundary)\r\n".data(using: .utf8)!)
        body.append("Content-Disposition: form-data; name=\"file\"; filename=\"import.csv\"\r\n".data(using: .utf8)!)
        body.append("Content-Type: text/csv\r\n\r\n".data(using: .utf8)!)
        body.append(fileData)
        body.append("\r\n--\(boundary)--\r\n".data(using: .utf8)!)
        
        request.httpBody = body
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            let ok = error == nil && ((response as? HTTPURLResponse).map { (200..<300).contains($0.statusCode) } ?? false)
            DispatchQueue.main.async {
                completion(ok)
            }
        }.resume()
    }
    
    func fetchUpNext(videoId: String, completion: @escaping ([Song]) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/upnext/\(videoId)") else {
            DispatchQueue.main.async { completion([]) }
            return
        }
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let data = data {
                do {
                    let songs = try JSONDecoder().decode([Song].self, from: data)
                    DispatchQueue.main.async { completion(songs) }
                } catch {
                    print("Error decoding upnext: \(error)")
                    DispatchQueue.main.async { completion([]) }
                }
            } else {
                DispatchQueue.main.async { completion([]) }
            }
        }.resume()
    }
    
    // MARK: - New ytmusicapi Endpoints
    
    func fetchExplore(completion: @escaping ([DashboardSection]) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/dashboard/explore/") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                let res = try? JSONDecoder().decode([DashboardSection].self, from: data)
                DispatchQueue.main.async { completion(res ?? []) }
            } else {
                DispatchQueue.main.async { completion([]) }
            }
        }.resume()
    }
    
    func fetchSongRelated(videoId: String, completion: @escaping (YTRelatedData?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/songs/\(videoId)/related") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                let res = try? JSONDecoder().decode(YTRelatedData.self, from: data)
                DispatchQueue.main.async { completion(res) }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func fetchSongCredits(videoId: String, completion: @escaping ([String: Any]?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/songs/\(videoId)/credits") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data, let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                DispatchQueue.main.async { completion(json) }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func fetchArtistAlbums(channelId: String, params: String, completion: @escaping ([AlbumRef]?) -> Void) {
        let url = "\(baseURL)/songs/artist/\(channelId)/albums?params=\(params)"
        guard let request = createRequest(for: url) else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                struct AlbumsResponse: Codable { let albums: [AlbumRef] }
                let res = try? JSONDecoder().decode(AlbumsResponse.self, from: data)
                DispatchQueue.main.async { completion(res?.albums) }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func fetchYTUserProfile(channelId: String, completion: @escaping (YTUserProfile?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/social/yt/users/\(channelId)") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                let res = try? JSONDecoder().decode(YTUserProfile.self, from: data)
                DispatchQueue.main.async { completion(res) }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
    
    func fetchPodcastChannel(channelId: String, completion: @escaping (PodcastChannel?) -> Void) {
        guard let request = createRequest(for: "\(baseURL)/podcasts/channel/\(channelId)") else { return }
        URLSession.shared.dataTask(with: request) { data, _, _ in
            if let data = data {
                struct Res: Codable { let channel: PodcastChannel }
                let res = try? JSONDecoder().decode(Res.self, from: data)
                DispatchQueue.main.async { completion(res?.channel) }
            } else {
                DispatchQueue.main.async { completion(nil) }
            }
        }.resume()
    }
}

// MARK: - ML Analytics Models
struct MLJobRun: Codable, Identifiable {
    let id: Int
    let status: String
    let started_at: Double
    let completed_at: Double?
    let users_processed: Int
    let recommendations_generated: Int
    let error_message: String?
}

// MARK: - ML Analytics API Methods
extension NetworkManager {
    /// Completion: runs, and whether the server refused access (401/403 — admin only).
    func fetchMLMetrics(completion: @escaping ([MLJobRun], Bool) -> Void) {
        guard let url = URL(string: "\(baseURL)/admin/jobs/ml/metrics") else {
            completion([], false)
            return
        }
        let request = AuthManager.shared.authorizedRequest(url: url, timeout: 15)
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let status = (response as? HTTPURLResponse)?.statusCode, status == 401 || status == 403 {
                AuthManager.shared.handleUnauthorized(response)
                DispatchQueue.main.async { completion([], true) }
                return
            }
            if let data = data {
                if let runs = try? JSONDecoder().decode([MLJobRun].self, from: data) {
                    DispatchQueue.main.async { completion(runs, false) }
                } else {
                    DispatchQueue.main.async { completion([], false) }
                }
            } else {
                DispatchQueue.main.async { completion([], false) }
            }
        }.resume()
    }
    
    func triggerMLJob(completion: @escaping (Bool) -> Void) {
        guard let url = URL(string: "\(baseURL)/admin/jobs/ml/trigger") else {
            completion(false)
            return
        }
        let request = AuthManager.shared.authorizedRequest(url: url, method: "POST", timeout: 30)
        
        URLSession.shared.dataTask(with: request) { data, response, error in
            AuthManager.shared.handleUnauthorized(response)
            DispatchQueue.main.async {
                if let httpResponse = response as? HTTPURLResponse, httpResponse.statusCode == 200 {
                    completion(true)
                } else {
                    completion(false)
                }
            }
        }.resume()
    }
}

