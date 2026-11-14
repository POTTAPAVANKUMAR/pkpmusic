import Foundation
import SwiftUI
import Combine

class ServerManager: ObservableObject {
    static let shared = ServerManager()
    
    @Published var systemStats: SystemMetrics? = nil
    @Published var containers: [DockerContainerInfo] = []
    @Published var services: [ServiceHealthInfo] = []
    
    @Published var isLoading: Bool = false
    @Published var isRefreshing: Bool = false
    @Published var isPruning: Bool = false
    @Published var actingContainerId: String? = nil
    
    @Published var selectedContainerLogs: String? = nil
    @Published var selectedContainerName: String? = nil
    @Published var isLoadingLogs: Bool = false
    
    @Published var alertMessage: String? = nil
    @Published var showAlert: Bool = false
    
    /// Set when the backend rejects admin requests (401/403). Views show "Admin access required".
    @Published var accessDenied: Bool = false
    /// Last connection error for the overview (nil when the last refresh succeeded).
    @Published var connectionError: String? = nil
    
    // File Explorer State
    @Published var currentDirectory: ServerDirectoryListing? = nil
    @Published var isLoadingDirectory: Bool = false
    @Published var currentFileDetail: ServerFileDetail? = nil
    @Published var isLoadingFile: Bool = false
    @Published var isSavingFile: Bool = false
    
    private var refreshTimer: AnyCancellable?
    private var baseURL: String { NetworkManager.shared.baseURL }
    
    init() {}
    
    func startMonitoring() {
        fetchOverviewData()
        // Refresh every 12 seconds while on the tab
        refreshTimer?.cancel()
        refreshTimer = Timer.publish(every: 12.0, on: .main, in: .common)
            .autoconnect()
            .sink { [weak self] _ in
                self?.refreshMetricsSilently()
            }
    }
    
    func stopMonitoring() {
        refreshTimer?.cancel()
        refreshTimer = nil
    }
    
    func fetchOverviewData() {
        isLoading = true
        let group = DispatchGroup()
        
        group.enter()
        fetchSystemTelemetry { group.leave() }
        
        group.enter()
        fetchContainers { group.leave() }
        
        group.enter()
        fetchServicesHealth { group.leave() }
        
        group.notify(queue: .main) {
            self.isLoading = false
            self.isRefreshing = false
        }
    }
    
    func refreshMetricsSilently() {
        // No point polling every 12s if the server already said we're not allowed.
        guard !isLoading && !isRefreshing && !accessDenied else { return }
        isRefreshing = true
        let group = DispatchGroup()
        
        group.enter()
        fetchSystemTelemetry { group.leave() }
        
        group.enter()
        fetchContainers { group.leave() }
        
        group.enter()
        fetchServicesHealth { group.leave() }
        
        group.notify(queue: .main) {
            self.isRefreshing = false
        }
    }
    
    // MARK: - Authenticated admin requests
    
    enum AdminResult {
        case success(Data)
        case denied
        case failure(String)
    }
    
    /// Performs a request against a `/admin/...` endpoint with the user's bearer token.
    /// The completion is always called on the main queue. 401/403 map to `.denied`
    /// (and flip `accessDenied`); other non-2xx statuses map to `.failure` with the
    /// server's `detail` message when present.
    func adminRequest(_ path: String,
                      method: String = "GET",
                      jsonBody: [String: String]? = nil,
                      timeout: TimeInterval = 10,
                      completion: @escaping (AdminResult) -> Void) {
        guard let url = URL(string: "\(baseURL)\(path)") else {
            DispatchQueue.main.async { completion(.failure("Invalid URL")) }
            return
        }
        var request = AuthManager.shared.authorizedRequest(url: url, method: method, timeout: timeout)
        if let jsonBody = jsonBody {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: jsonBody)
        }
        
        URLSession.shared.dataTask(with: request) { [weak self] data, response, error in
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if status == 401 { AuthManager.shared.handleUnauthorized(response) }
            DispatchQueue.main.async {
                if let error = error {
                    completion(.failure(error.localizedDescription))
                    return
                }
                if status == 401 || status == 403 {
                    self?.accessDenied = true
                    completion(.denied)
                    return
                }
                self?.accessDenied = false
                guard (200..<300).contains(status) else {
                    var message = "Server returned \(status)"
                    if let data = data,
                       let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       let detail = json["detail"] as? String {
                        message = detail
                    }
                    completion(.failure(message))
                    return
                }
                completion(.success(data ?? Data()))
            }
        }.resume()
    }
    
    private func showError(_ message: String) {
        alertMessage = message
        showAlert = true
    }
    
    // MARK: - API Calls
    
    func fetchSystemTelemetry(completion: (() -> Void)? = nil) {
        adminRequest("/admin/server/system", timeout: 8) { result in
            defer { completion?() }
            switch result {
            case .success(let data):
                guard let stats = try? JSONDecoder().decode(SystemMetrics.self, from: data) else {
                    print("Error decoding system stats")
                    return
                }
                self.connectionError = nil
                self.systemStats = stats
                
                let runningCount = self.containers.filter { $0.is_running }.count
                let serverData = WidgetServerData(
                    hostname: stats.hostname,
                    local_ip: stats.local_ip,
                    uptime_formatted: stats.uptime_formatted,
                    cpu_usage_pct: stats.cpu_usage_pct,
                    temperature_c: stats.temperature_c,
                    memory_used_formatted: stats.memory.used_formatted,
                    memory_total_formatted: stats.memory.total_formatted,
                    memory_usage_pct: stats.memory.usage_pct,
                    disk_used_formatted: stats.disk.used_formatted,
                    disk_total_formatted: stats.disk.total_formatted,
                    disk_usage_pct: stats.disk.usage_pct,
                    containers_running: runningCount,
                    containers_total: self.containers.count,
                    is_online: true,
                    timestamp: Date().timeIntervalSince1970
                )
                AppGroupStore.shared.syncServerData(serverData)
            case .denied:
                break
            case .failure(let message):
                self.connectionError = message
            }
        }
    }
    
    func fetchContainers(completion: (() -> Void)? = nil) {
        adminRequest("/admin/server/containers", timeout: 8) { result in
            defer { completion?() }
            if case .success(let data) = result {
                if let list = try? JSONDecoder().decode([DockerContainerInfo].self, from: data) {
                    self.containers = list
                } else {
                    print("Error decoding containers")
                }
            }
        }
    }
    
    func fetchServicesHealth(completion: (() -> Void)? = nil) {
        adminRequest("/admin/server/services", timeout: 8) { result in
            defer { completion?() }
            if case .success(let data) = result {
                if let list = try? JSONDecoder().decode([ServiceHealthInfo].self, from: data) {
                    self.services = list
                } else {
                    print("Error decoding services health")
                }
            }
        }
    }
    
    // MARK: - Container Actions
    
    func performContainerAction(container: DockerContainerInfo, action: String) {
        actingContainerId = container.id
        adminRequest("/admin/server/containers/\(container.id)/action", method: "POST",
                     jsonBody: ["action": action], timeout: 15) { result in
            self.actingContainerId = nil
            switch result {
            case .success:
                // Refresh containers list after action
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) {
                    self.fetchContainers()
                }
            case .denied:
                self.showError("Admin access required.")
            case .failure(let message):
                self.showError("Failed to \(action) container: \(message)")
            }
        }
    }
    
    // MARK: - Container Logs
    
    func fetchContainerLogs(container: DockerContainerInfo, tail: Int = 150) {
        selectedContainerName = container.name
        selectedContainerLogs = nil
        isLoadingLogs = true
        
        adminRequest("/admin/server/containers/\(container.id)/logs?tail=\(tail)", timeout: 10) { result in
            // Ignore a late response for a container the user is no longer looking at.
            guard self.selectedContainerName == container.name else { return }
            self.isLoadingLogs = false
            switch result {
            case .success(let data):
                if let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   let logs = json["logs"] as? String {
                    self.selectedContainerLogs = logs.isEmpty ? "No logs output." : logs
                } else {
                    self.selectedContainerLogs = String(data: data, encoding: .utf8) ?? "Unreadable log output."
                }
            case .denied:
                self.selectedContainerLogs = "Admin access required."
            case .failure(let message):
                self.selectedContainerLogs = "Failed to load logs: \(message)"
            }
        }
    }
    
    // MARK: - Prune Docker
    
    func pruneDocker() {
        isPruning = true
        adminRequest("/admin/server/docker/prune", method: "POST", timeout: 30) { result in
            self.isPruning = false
            switch result {
            case .success(let data):
                if let result = try? JSONDecoder().decode(ServerPruneResult.self, from: data) {
                    if result.success {
                        let saved = result.space_reclaimed_formatted ?? "0 B"
                        let cont = result.containers_deleted ?? 0
                        let img = result.images_deleted ?? 0
                        self.alertMessage = "Cleaned \(saved) space!\nRemoved \(cont) stopped containers & \(img) unused images."
                    } else {
                        self.alertMessage = "Prune error: \(result.error ?? "Unknown")"
                    }
                } else {
                    self.alertMessage = "Cleaned up Docker cache successfully!"
                }
                self.showAlert = true
                self.fetchSystemTelemetry()
                self.fetchContainers()
            case .denied:
                self.showError("Admin access required.")
            case .failure(let message):
                self.showError("Prune failed: \(message)")
            }
        }
    }
    
    // MARK: - File Explorer Networking
    
    private func encodedPathQuery(_ path: String) -> String? {
        // .urlQueryAllowed keeps '&', '+', '=' which would break the query string.
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&+=?#")
        return path.addingPercentEncoding(withAllowedCharacters: allowed)
    }
    
    func fetchDirectory(path: String = "~", completion: (() -> Void)? = nil) {
        isLoadingDirectory = true
        guard let encodedPath = encodedPathQuery(path) else {
            isLoadingDirectory = false
            completion?()
            return
        }
        
        adminRequest("/admin/server/fs/list?path=\(encodedPath)", timeout: 10) { result in
            self.isLoadingDirectory = false
            defer { completion?() }
            switch result {
            case .success(let data):
                do {
                    self.currentDirectory = try JSONDecoder().decode(ServerDirectoryListing.self, from: data)
                } catch {
                    print("Error decoding directory listing: \(error)")
                    self.showError("Could not read directory listing.")
                }
            case .denied:
                self.currentDirectory = nil
            case .failure(let message):
                self.showError("Failed to load directory: \(message)")
            }
        }
    }
    
    func readFile(path: String, completion: (() -> Void)? = nil) {
        isLoadingFile = true
        currentFileDetail = nil
        guard let encodedPath = encodedPathQuery(path) else {
            isLoadingFile = false
            completion?()
            return
        }
        
        adminRequest("/admin/server/fs/read?path=\(encodedPath)", timeout: 12) { result in
            self.isLoadingFile = false
            defer { completion?() }
            switch result {
            case .success(let data):
                if let detail = try? JSONDecoder().decode(ServerFileDetail.self, from: data) {
                    self.currentFileDetail = detail
                } else {
                    self.showError("Could not parse file content.")
                }
            case .denied:
                self.showError("Admin access required.")
            case .failure(let message):
                self.showError("Failed to open file: \(message)")
            }
        }
    }
    
    func writeFile(path: String, content: String, completion: ((Bool) -> Void)? = nil) {
        isSavingFile = true
        adminRequest("/admin/server/fs/write", method: "POST",
                     jsonBody: ["path": path, "content": content], timeout: 15) { result in
            self.isSavingFile = false
            switch result {
            case .success:
                self.showError("File saved successfully!")
                completion?(true)
            case .denied:
                self.showError("Admin access required.")
                completion?(false)
            case .failure(let message):
                self.showError("Save failed: \(message)")
                completion?(false)
            }
        }
    }
    
    func createFolder(path: String, name: String, completion: ((Bool) -> Void)? = nil) {
        adminRequest("/admin/server/fs/mkdir", method: "POST",
                     jsonBody: ["path": path, "name": name], timeout: 10) { result in
            self.handleMutation(result, failurePrefix: "Failed to create folder", refreshPath: path, completion: completion)
        }
    }
    
    func deleteItem(path: String, parentPath: String, completion: ((Bool) -> Void)? = nil) {
        guard let encodedPath = encodedPathQuery(path) else {
            completion?(false)
            return
        }
        adminRequest("/admin/server/fs/delete?path=\(encodedPath)", method: "DELETE", timeout: 10) { result in
            self.handleMutation(result, failurePrefix: "Failed to delete", refreshPath: parentPath, completion: completion)
        }
    }
    
    func renameItem(oldPath: String, newName: String, parentPath: String, completion: ((Bool) -> Void)? = nil) {
        adminRequest("/admin/server/fs/rename", method: "POST",
                     jsonBody: ["old_path": oldPath, "new_name": newName], timeout: 10) { result in
            self.handleMutation(result, failurePrefix: "Failed to rename", refreshPath: parentPath, completion: completion)
        }
    }
    
    private func handleMutation(_ result: AdminResult, failurePrefix: String, refreshPath: String, completion: ((Bool) -> Void)?) {
        switch result {
        case .success:
            fetchDirectory(path: refreshPath)
            completion?(true)
        case .denied:
            showError("Admin access required.")
            completion?(false)
        case .failure(let message):
            showError("\(failurePrefix): \(message)")
            completion?(false)
        }
    }
}
