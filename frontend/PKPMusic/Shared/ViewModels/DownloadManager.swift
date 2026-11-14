import Foundation
import Combine

class DownloadManager: NSObject, ObservableObject {
    static let shared = DownloadManager()
    
    @Published var downloadedSongs: [Song] = []
    @Published var activeDownloads: [String: Double] = [:] // songId -> progress (0.0 to 1.0)
    
    private var urlSession: URLSession!
    private let fileManager = FileManager.default
    
    private let downloadsKey = "offline_songs.json"
    
    override init() {
        super.init()
        let config = URLSessionConfiguration.background(withIdentifier: "com.pkpmusic.backgroundDownloads")
        self.urlSession = URLSession(configuration: config, delegate: self, delegateQueue: nil)
        loadMetadata()
    }
    
    // MARK: - Paths
    private func getDocumentsDirectory() -> URL {
        return fileManager.urls(for: .documentDirectory, in: .userDomainMask)[0]
    }
    
    private func getMetadataFileURL() -> URL {
        return getDocumentsDirectory().appendingPathComponent(downloadsKey)
    }
    
    private func getLocalFileURL(for songId: String) -> URL {
        return getDocumentsDirectory().appendingPathComponent("\(songId).m4a")
    }
    
    // MARK: - Public API
    
    func isDownloaded(songId: String) -> Bool {
        return downloadedSongs.contains(where: { $0.id == songId }) && fileManager.fileExists(atPath: getLocalFileURL(for: songId).path)
    }
    
    func localURL(for songId: String) -> URL? {
        let m4aUrl = getLocalFileURL(for: songId)
        if fileManager.fileExists(atPath: m4aUrl.path) {
            return m4aUrl
        }
        
        let mp3Url = getDocumentsDirectory().appendingPathComponent("\(songId).mp3")
        if fileManager.fileExists(atPath: mp3Url.path) {
            return mp3Url
        }
        
        return nil
    }
    
    func download(song: Song) {
        guard !isDownloaded(songId: song.id), activeDownloads[song.id] == nil else { return }
        
        guard let url = NetworkManager.shared.getStreamURL(for: song.id) else { return }
        var request = URLRequest(url: url)
        AuthManager.shared.authorize(&request)
        
        let task = urlSession.downloadTask(with: request)
        // The song id travels with the task itself: no shared dictionary touched from the
        // delegate queue, and it survives app relaunches of the background session.
        task.taskDescription = song.id
        
        // Temporarily store song metadata in memory until download completes
        UserDefaults.standard.set(try? JSONEncoder().encode(song), forKey: "pending_song_\(song.id)")
        
        DispatchQueue.main.async {
            self.activeDownloads[song.id] = 0.0
        }
        
        task.resume()
    }
    
    func removeDownload(songId: String) {
        while let url = localURL(for: songId) { // .m4a and legacy .mp3
            guard (try? fileManager.removeItem(at: url)) != nil else { break }
        }
        
        DispatchQueue.main.async {
            self.downloadedSongs.removeAll { $0.id == songId }
            self.saveMetadata()
        }
    }
    
    func removeAllDownloads() {
        for song in downloadedSongs {
            while let url = localURL(for: song.id) {
                guard (try? fileManager.removeItem(at: url)) != nil else { break }
            }
        }
        
        DispatchQueue.main.async {
            self.downloadedSongs.removeAll()
            self.saveMetadata()
        }
    }
    
    // MARK: - Persistence
    
    private func saveMetadata() {
        if let data = try? JSONEncoder().encode(downloadedSongs) {
            try? data.write(to: getMetadataFileURL())
        }
    }
    
    private func loadMetadata() {
        if let data = try? Data(contentsOf: getMetadataFileURL()),
           let songs = try? JSONDecoder().decode([Song].self, from: data) {
            DispatchQueue.main.async {
                self.downloadedSongs = songs
            }
        }
    }
}

extension DownloadManager: URLSessionDownloadDelegate {
    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didWriteData bytesWritten: Int64, totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {
        guard let songId = downloadTask.taskDescription else { return }
        // Size is unknown (-1) for chunked/proxied responses; show indeterminate progress.
        guard totalBytesExpectedToWrite > 0 else { return }
        let progress = min(1.0, Double(totalBytesWritten) / Double(totalBytesExpectedToWrite))
        DispatchQueue.main.async {
            self.activeDownloads[songId] = max(0.01, progress)
        }
    }
    
    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo location: URL) {
        guard let songId = downloadTask.taskDescription else { return }
        let destinationURL = getLocalFileURL(for: songId)
        
        // Don't save an error page (401/404/500 JSON) as an .m4a — it would be "downloaded" but unplayable.
        if let http = downloadTask.response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
            print("Download failed for \(songId): HTTP \(http.statusCode)")
            if http.statusCode == 401 { AuthManager.shared.handleUnauthorized(http) }
            DispatchQueue.main.async {
                self.activeDownloads.removeValue(forKey: songId)
                UserDefaults.standard.removeObject(forKey: "pending_song_\(songId)")
            }
            return
        }
        
        // Move the temp file to documents
        try? fileManager.removeItem(at: destinationURL) // Remove if exists
        do {
            try fileManager.moveItem(at: location, to: destinationURL)
            
            // Reconstruct the song and save metadata
            if let data = UserDefaults.standard.data(forKey: "pending_song_\(songId)"),
               let song = try? JSONDecoder().decode(Song.self, from: data) {
                
                DispatchQueue.main.async {
                    if !self.downloadedSongs.contains(where: { $0.id == song.id }) {
                        self.downloadedSongs.append(song)
                        self.saveMetadata()
                    }
                    self.activeDownloads.removeValue(forKey: songId)
                    UserDefaults.standard.removeObject(forKey: "pending_song_\(songId)")
                }
            } else {
                DispatchQueue.main.async { self.activeDownloads.removeValue(forKey: songId) }
            }
        } catch {
            print("Error moving downloaded file: \(error)")
            DispatchQueue.main.async {
                self.activeDownloads.removeValue(forKey: songId)
            }
        }
    }
    
    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error = error, let songId = task.taskDescription {
            print("Download failed for \(songId): \(error)")
            DispatchQueue.main.async {
                self.activeDownloads.removeValue(forKey: songId)
            }
        }
    }
}
