import Foundation
import AVFoundation
import MediaPlayer
import Combine
#if os(iOS)
import UIKit
#endif

/// Holds the fast-changing playback position separately from `AudioPlayerManager`.
/// The position updates twice a second; publishing it on the manager itself would
/// re-render every view that observes the manager (every song row, Home, Library…).
/// Only views that actually display the position observe this object.
final class PlaybackClock: ObservableObject {
    @Published var progress: Double = 0.0
}

class AudioPlayerManager: ObservableObject {
    static let shared = AudioPlayerManager()

    /// Single long-lived player. Tracks are swapped with `replaceCurrentItem`,
    /// which is cheaper than building a new AVPlayer per track and keeps the
    /// video layer / AirPlay route attached across track changes.
    @Published var player: AVPlayer?
    private var timeObserver: Any?

    @Published var isPlaying = false
    @Published var isLoading = false
    @Published var playbackError: String?
    @Published var currentSong: Song?
    @Published var duration: Double = 0.0

    /// Playback position (seconds). Not @Published on purpose — observe `clock` to display it.
    let clock = PlaybackClock()
    var progress: Double {
        get { clock.progress }
        set { clock.progress = newValue }
    }

    @Published var isShuffled = false
    @Published var isAutoPlayEnabled = true
    @Published var isVideoMode = false
    @Published var videoQuality: String = UserDefaults.standard.string(forKey: "videoQuality") ?? "auto"

    enum RepeatMode {
        case off, all, one
    }
    @Published var repeatMode: RepeatMode = .off

    private var originalQueue: [Song] = []
    @Published var queue: [Song] = []
    @Published var currentIndex: Int = 0

    private var statusObservation: NSKeyValueObservation?
    private var bufferObservation: NSKeyValueObservation?
    private var likelyToKeepUpObservation: NSKeyValueObservation?
    private var itemObservers: [NSObjectProtocol] = []
    private var retryWorkItem: DispatchWorkItem?

    /// Incremented every time a new track load starts. Async callbacks capture it and
    /// bail out if the user has moved on to another track in the meantime.
    private var loadGeneration = 0
    /// Consecutive load failures. Used to stop auto-skipping through the whole queue when offline.
    private var consecutiveFailures = 0
    private let maxConsecutiveFailures = 3
    private var isFetchingUpNext = false
    private var wasPlayingBeforeInterruption = false

    /// Asset for the next track, created ahead of time so the transition starts faster.
    private var preloadedAsset: (url: URL, asset: AVURLAsset, createdAt: Date)?

    /// Cached artwork for the lock screen so play/pause/seek don't re-download it.
    private var nowPlayingArtwork: (songId: String, artwork: MPMediaItemArtwork)?

    init() {
        configureAudioSession()
        setupRemoteTransportControls()
        setupSessionObservers()
    }

    // MARK: - Audio Session

    private func configureAudioSession() {
        #if os(iOS)
        do {
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .default, policy: .longFormAudio)
        } catch {
            print("Failed to configure audio session: \(error)")
        }
        #endif
    }

    private func activateAudioSession() {
        #if os(iOS)
        do {
            try AVAudioSession.sharedInstance().setActive(true)
        } catch {
            print("Failed to activate audio session: \(error)")
        }
        #endif
    }

    private func setupSessionObservers() {
        let center = NotificationCenter.default
        center.addObserver(self, selector: #selector(handleAudioSessionInterruption(_:)),
                           name: AVAudioSession.interruptionNotification,
                           object: AVAudioSession.sharedInstance())
        #if os(iOS)
        center.addObserver(self, selector: #selector(handleRouteChange(_:)),
                           name: AVAudioSession.routeChangeNotification,
                           object: AVAudioSession.sharedInstance())
        center.addObserver(self, selector: #selector(handleMediaServicesReset(_:)),
                           name: AVAudioSession.mediaServicesWereResetNotification,
                           object: AVAudioSession.sharedInstance())
        #endif
    }

    @objc private func handleAudioSessionInterruption(_ notification: Notification) {
        guard let userInfo = notification.userInfo,
              let typeValue = userInfo[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: typeValue) else { return }
        let optionsValue = userInfo[AVAudioSessionInterruptionOptionKey] as? UInt

        DispatchQueue.main.async {
            switch type {
            case .began:
                self.wasPlayingBeforeInterruption = self.isPlaying
                if self.isPlaying { self.pause() }
            case .ended:
                let options = AVAudioSession.InterruptionOptions(rawValue: optionsValue ?? 0)
                // Only resume if we were the ones playing when the interruption started.
                if options.contains(.shouldResume) && self.wasPlayingBeforeInterruption {
                    self.resume()
                }
                self.wasPlayingBeforeInterruption = false
            @unknown default:
                break
            }
        }
    }

    #if os(iOS)
    /// Headphones unplugged / Bluetooth disconnected → pause (AVPlayer stops on its own,
    /// but our published state and the lock screen would otherwise still say "playing").
    @objc private func handleRouteChange(_ notification: Notification) {
        guard let userInfo = notification.userInfo,
              let reasonValue = userInfo[AVAudioSessionRouteChangeReasonKey] as? UInt,
              let reason = AVAudioSession.RouteChangeReason(rawValue: reasonValue),
              reason == .oldDeviceUnavailable else { return }
        DispatchQueue.main.async {
            if self.isPlaying { self.pause() }
        }
    }

    @objc private func handleMediaServicesReset(_ notification: Notification) {
        DispatchQueue.main.async {
            self.configureAudioSession()
            self.setupRemoteTransportControls()
            if let song = self.currentSong {
                let position = self.progress
                let wasPlaying = self.isPlaying
                self.player = nil
                self.timeObserver = nil
                self.play(song: song, startTime: position)
                if !wasPlaying { self.pause() }
            }
        }
    }
    #endif

    // MARK: - Settings

    func setVideoQuality(_ quality: String) {
        self.videoQuality = quality
        UserDefaults.standard.set(quality, forKey: "videoQuality")

        if let currentSong = currentSong, isVideoMode {
            let wasPlaying = isPlaying
            play(song: currentSong, startTime: progress)
            if !wasPlaying { pause() }
        }
    }

    func setVideoMode(_ video: Bool) {
        guard isVideoMode != video, let song = currentSong else { return }
        isVideoMode = video

        if DownloadManager.shared.isDownloaded(songId: song.id) { return }

        let currentTime = progress
        let wasPlaying = isPlaying

        play(song: song, startTime: currentTime)
        if !wasPlaying {
            pause()
        }
    }

    // MARK: - Playback

    func playSong(songId: String) {
        let tempSong = Song(id: songId, title: "Shared Song", artist: "Unknown", album: nil, albumId: nil, durationMs: nil, coverArtUrl: nil)
        play(song: tempSong)
    }

    /// Starts playing `song`.
    /// - Parameters:
    ///   - newQueue: when non-empty, replaces the play queue (the song is located inside it).
    ///     When empty and `song` is not the current queue entry, a fresh queue starting with
    ///     `song` is created (Autoplay then extends it).
    ///   - startTime: resume position, used when re-loading the same song (video mode/quality).
    func play(song: Song, in newQueue: [Song] = [], at index: Int = 0, startTime: Double = 0.0) {
        if !newQueue.isEmpty {
            originalQueue = newQueue
            if isShuffled {
                shuffleQueue(startingWith: song)
            } else {
                queue = newQueue
                if newQueue.indices.contains(index), newQueue[index].id == song.id {
                    currentIndex = index
                } else if let found = newQueue.firstIndex(where: { $0.id == song.id }) {
                    currentIndex = found
                } else {
                    queue.insert(song, at: 0)
                    originalQueue = queue
                    currentIndex = 0
                }
            }
        } else if !(queue.indices.contains(currentIndex) && queue[currentIndex].id == song.id) {
            originalQueue = [song]
            queue = [song]
            currentIndex = 0
        }

        loadAndPlay(song: song, startTime: startTime)
    }

    private func streamURL(for song: Song) -> URL? {
        if let localUrl = DownloadManager.shared.localURL(for: song.id) {
            return localUrl
        }
        return NetworkManager.shared.getStreamURL(for: song.id, video: isVideoMode, quality: videoQuality)
    }

    private func ensurePlayer() -> AVPlayer {
        if let existing = player { return existing }
        let newPlayer = AVPlayer()
        newPlayer.automaticallyWaitsToMinimizeStalling = true
        #if os(iOS)
        newPlayer.audiovisualBackgroundPlaybackPolicy = .continuesIfPossible
        newPlayer.preventsDisplaySleepDuringVideoPlayback = false
        #endif
        player = newPlayer
        setupTimeObserver(on: newPlayer)
        return newPlayer
    }

    private func detachCurrentItem() {
        retryWorkItem?.cancel()
        retryWorkItem = nil

        itemObservers.forEach { NotificationCenter.default.removeObserver($0) }
        itemObservers.removeAll()

        statusObservation?.invalidate()
        statusObservation = nil
        bufferObservation?.invalidate()
        bufferObservation = nil
        likelyToKeepUpObservation?.invalidate()
        likelyToKeepUpObservation = nil
    }

    private func loadAndPlay(song: Song, startTime: Double = 0.0) {
        detachCurrentItem()
        loadGeneration += 1

        guard let url = streamURL(for: song) else {
            player?.pause()
            playbackError = "Invalid song URL"
            isPlaying = false
            isLoading = false
            return
        }

        let isResume = startTime > 0 && currentSong?.id == song.id

        let playerItem: AVPlayerItem
        if let preload = preloadedAsset, preload.url == url, Date().timeIntervalSince(preload.createdAt) < 20 * 60 {
            playerItem = AVPlayerItem(asset: preload.asset)
        } else {
            playerItem = AVPlayerItem(url: url)
        }
        preloadedAsset = nil
        playerItem.preferredForwardBufferDuration = 10.0

        currentSong = song
        isPlaying = true
        isLoading = true
        playbackError = nil
        progress = max(0, startTime)
        duration = Double(song.durationMs ?? 0) / 1000.0

        observe(item: playerItem, song: song)

        activateAudioSession()
        let avPlayer = ensurePlayer()
        avPlayer.replaceCurrentItem(with: playerItem)
        if startTime > 0 {
            avPlayer.seek(to: CMTime(seconds: startTime, preferredTimescale: 1000), toleranceBefore: .zero, toleranceAfter: .zero)
        }
        avPlayer.play()

        updateNowPlayingInfo(song: song)
        if !isResume {
            NetworkManager.shared.recordHistory(songId: song.id)
        }

        // Keep Autoplay ahead of the listener so the end of the queue never stalls.
        if isAutoPlayEnabled && currentIndex >= queue.count - 2 {
            fetchMoreForUpNext { [weak self] _ in self?.prepareNextTrack() }
        }
        prepareNextTrack()
    }

    private func observe(item playerItem: AVPlayerItem, song: Song) {
        // Every callback checks that `item` is still the player's current item, so a
        // late callback from a track the user already skipped can't touch the new track.
        statusObservation = playerItem.observe(\.status, options: [.new, .initial]) { [weak self] item, _ in
            DispatchQueue.main.async {
                guard let self = self, item === self.player?.currentItem else { return }
                switch item.status {
                case .readyToPlay:
                    self.isLoading = !item.isPlaybackLikelyToKeepUp && self.isPlaying
                    self.playbackError = nil
                    let seconds = item.duration.seconds
                    if seconds.isFinite && seconds > 0 {
                        self.duration = seconds
                    }
                    self.updateNowPlayingPlaybackState()
                case .failed:
                    print("Playback failed for \(song.title): \(item.error?.localizedDescription ?? "unknown error")")
                    self.handlePlaybackFailure(of: song)
                case .unknown:
                    break
                @unknown default:
                    break
                }
            }
        }

        likelyToKeepUpObservation = playerItem.observe(\.isPlaybackLikelyToKeepUp, options: [.new]) { [weak self] item, _ in
            DispatchQueue.main.async {
                guard let self = self, item === self.player?.currentItem else { return }
                if item.isPlaybackLikelyToKeepUp {
                    self.isLoading = false
                }
            }
        }

        bufferObservation = playerItem.observe(\.isPlaybackBufferEmpty, options: [.new]) { [weak self] item, _ in
            DispatchQueue.main.async {
                guard let self = self, item === self.player?.currentItem else { return }
                if item.isPlaybackBufferEmpty && self.isPlaying {
                    self.isLoading = true
                }
            }
        }

        let center = NotificationCenter.default
        itemObservers.append(center.addObserver(forName: .AVPlayerItemDidPlayToEndTime, object: playerItem, queue: .main) { [weak self, weak playerItem] _ in
            guard let self = self, let playerItem = playerItem, playerItem === self.player?.currentItem else { return }
            self.handleTrackEnded()
        })
        itemObservers.append(center.addObserver(forName: .AVPlayerItemFailedToPlayToEndTime, object: playerItem, queue: .main) { [weak self, weak playerItem] note in
            guard let self = self, let playerItem = playerItem, playerItem === self.player?.currentItem else { return }
            let err = note.userInfo?[AVPlayerItemFailedToPlayToEndTimeErrorKey] as? Error
            print("Song failed to play to end: \(err?.localizedDescription ?? "unknown")")
            self.handlePlaybackFailure(of: song)
        })
    }

    private func handlePlaybackFailure(of song: Song) {
        guard currentSong?.id == song.id else { return }
        isLoading = false
        consecutiveFailures += 1

        // Offline / server down: stop instead of cycling through the whole queue forever.
        if consecutiveFailures >= maxConsecutiveFailures {
            player?.pause()
            isPlaying = false
            playbackError = "Playback failed. Check your connection and try again."
            updateNowPlayingPlaybackState()
            return
        }

        playbackError = "Could not load audio. Skipping..."
        let generation = loadGeneration
        let workItem = DispatchWorkItem { [weak self] in
            guard let self = self, self.loadGeneration == generation else { return }
            self.playNext(isAutoPlay: true)
        }
        retryWorkItem = workItem
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5, execute: workItem)
    }

    private func handleTrackEnded() {
        if repeatMode == .one {
            seek(to: 0)
            resume()
        } else {
            playNext(isAutoPlay: true)
        }
    }

    /// Warm up the next track: ask the backend to resolve/cache its stream URL and
    /// start loading the asset so the next `play` begins almost immediately.
    private func prepareNextTrack() {
        guard currentIndex + 1 < queue.count else { return }
        let nextSong = queue[currentIndex + 1]
        if DownloadManager.shared.isDownloaded(songId: nextSong.id) { return }

        NetworkManager.shared.prefetchStream(videoId: nextSong.id)

        guard let url = NetworkManager.shared.getStreamURL(for: nextSong.id, video: isVideoMode, quality: videoQuality) else { return }
        if preloadedAsset?.url == url { return }
        let asset = AVURLAsset(url: url)
        preloadedAsset = (url, asset, Date())
        Task {
            do {
                _ = try await asset.load(.isPlayable)
            } catch {
                // Don't reuse an asset whose load failed; a fresh one will be created.
                DispatchQueue.main.async {
                    let manager = AudioPlayerManager.shared
                    if manager.preloadedAsset?.asset === asset { manager.preloadedAsset = nil }
                }
            }
        }
    }

    /// Stops playback completely and clears the queue (used on logout).
    func stop() {
        detachCurrentItem()
        loadGeneration += 1
        player?.pause()
        player?.replaceCurrentItem(with: nil)
        preloadedAsset = nil
        isPlaying = false
        isLoading = false
        playbackError = nil
        currentSong = nil
        progress = 0
        duration = 0
        queue = []
        originalQueue = []
        currentIndex = 0
        consecutiveFailures = 0
        nowPlayingArtwork = nil
        MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
        #if os(iOS)
        AppGroupStore.shared.clearCurrentSong()
        #endif
    }

    // MARK: - Queue Management

    func insertNext(song: Song) {
        if queue.isEmpty {
            play(song: song)
            return
        }
        let insertIndex = min(currentIndex + 1, queue.count)
        queue.insert(song, at: insertIndex)

        // Keep the un-shuffled order in sync so turning shuffle off doesn't drop it.
        if let current = currentSong, let origIdx = originalQueue.firstIndex(where: { $0.id == current.id }) {
            originalQueue.insert(song, at: origIdx + 1)
        } else {
            originalQueue.append(song)
        }
        prepareNextTrack()
    }

    func addToQueue(song: Song) {
        if queue.isEmpty {
            play(song: song)
            return
        }
        queue.append(song)
        originalQueue.append(song)
        if currentIndex + 1 == queue.count - 1 {
            prepareNextTrack()
        }
    }

    func playSongInQueue(at index: Int) {
        guard queue.indices.contains(index) else { return }
        currentIndex = index
        consecutiveFailures = 0
        play(song: queue[index])
    }

    func removeFromQueue(at index: Int) {
        guard queue.indices.contains(index) else { return }
        let removed = queue.remove(at: index)
        if let origIdx = originalQueue.firstIndex(where: { $0.id == removed.id }) {
            originalQueue.remove(at: origIdx)
        }

        if index < currentIndex {
            currentIndex -= 1
        } else if index == currentIndex {
            // Removed the playing track: continue with whatever now sits at this index.
            if queue.isEmpty {
                stop()
            } else if currentIndex < queue.count {
                play(song: queue[currentIndex])
            } else {
                currentIndex = queue.count - 1
                pause()
                seek(to: 0)
            }
        }
        if index == currentIndex + 1 {
            prepareNextTrack()
        }
    }

    func moveInQueue(from source: IndexSet, to destination: Int) {
        // Track the playing entry by position (not by id) so duplicates are handled correctly.
        var positions = Array(queue.indices)
        positions.move(fromOffsets: source, toOffset: destination)
        queue.move(fromOffsets: source, toOffset: destination)
        if let newIdx = positions.firstIndex(of: currentIndex) {
            currentIndex = newIdx
        }
        prepareNextTrack()
    }

    func clearUpcomingQueue() {
        guard !queue.isEmpty, currentIndex < queue.count else { return }
        queue = Array(queue[0...currentIndex])
        let kept = Set(queue.map { $0.id })
        originalQueue = originalQueue.filter { kept.contains($0.id) }
        preloadedAsset = nil
    }

    func toggleShuffle() {
        setShuffle(!isShuffled)
    }

    private func setShuffle(_ enabled: Bool) {
        isShuffled = enabled
        if enabled, let current = currentSong {
            shuffleQueue(startingWith: current)
        } else if let current = currentSong, let idx = originalQueue.firstIndex(where: { $0.id == current.id }) {
            queue = originalQueue
            currentIndex = idx
        }
        preloadedAsset = nil
        prepareNextTrack()
    }

    func toggleRepeat() {
        switch repeatMode {
        case .off: repeatMode = .all
        case .all: repeatMode = .one
        case .one: repeatMode = .off
        }
    }

    private func shuffleQueue(startingWith song: Song) {
        var remaining = originalQueue
        if let idx = remaining.firstIndex(where: { $0.id == song.id }) {
            remaining.remove(at: idx)
        }
        remaining.shuffle()
        queue = [song] + remaining
        currentIndex = 0
    }

    private func setupTimeObserver(on avPlayer: AVPlayer) {
        let interval = CMTime(seconds: 0.5, preferredTimescale: CMTimeScale(NSEC_PER_SEC))
        timeObserver = avPlayer.addPeriodicTimeObserver(forInterval: interval, queue: .main) { [weak self] time in
            guard let self = self, let item = self.player?.currentItem else { return }
            let seconds = time.seconds
            if seconds.isFinite {
                self.progress = seconds
                // A track that actually plays proves the connection works again.
                if seconds > 2 && self.consecutiveFailures > 0 {
                    self.consecutiveFailures = 0
                }
            }
            let total = item.duration.seconds
            // Only publish when it changes; assigning @Published always re-renders observers.
            if total.isFinite && total > 0 && abs(total - self.duration) > 0.5 {
                self.duration = total
                self.updateNowPlayingPlaybackState()
            }
        }
    }

    func seek(to time: Double) {
        guard let player = player else { return }
        let target = max(0, time)
        progress = target
        player.seek(to: CMTime(seconds: target, preferredTimescale: 1000)) { [weak self] _ in
            DispatchQueue.main.async {
                self?.updateNowPlayingPlaybackState()
            }
        }
    }

    func playNext(isAutoPlay: Bool = false) {
        guard !queue.isEmpty else { return }
        if !isAutoPlay { consecutiveFailures = 0 }

        if currentIndex < queue.count - 1 {
            currentIndex += 1
            play(song: queue[currentIndex])
        } else if repeatMode == .all {
            // Repeat-all loops the queue (it takes precedence over Autoplay radio).
            currentIndex = 0
            play(song: queue[0])
        } else if isAutoPlayEnabled {
            // Reached the end: fetch more and continue, unless the user picked something else meanwhile.
            let generation = loadGeneration
            fetchMoreForUpNext { [weak self] success in
                guard let self = self, self.loadGeneration == generation, !self.queue.isEmpty else { return }
                if success && self.currentIndex < self.queue.count - 1 {
                    self.currentIndex += 1
                    self.play(song: self.queue[self.currentIndex])
                } else if isAutoPlay {
                    self.pause()
                    self.seek(to: 0)
                }
            }
        } else if !isAutoPlay && isShuffled {
            currentIndex = 0
            play(song: queue[currentIndex])
        } else {
            pause()
            seek(to: 0)
        }
    }
    
    private func fetchMoreForUpNext(completion: ((Bool) -> Void)? = nil) {
        guard let lastSong = queue.last, !isFetchingUpNext else {
            completion?(false)
            return
        }
        isFetchingUpNext = true

        NetworkManager.shared.fetchUpNext(videoId: lastSong.id) { [weak self] newSongs in
            guard let self = self else { return }
            self.isFetchingUpNext = false

            let existing = Set(self.queue.map { $0.id })
            var seen = Set<String>()
            let uniqueSongs = newSongs.filter { !existing.contains($0.id) && seen.insert($0.id).inserted }
            if !uniqueSongs.isEmpty {
                self.queue.append(contentsOf: uniqueSongs)
                self.originalQueue.append(contentsOf: uniqueSongs)
                completion?(true)
            } else {
                completion?(false)
            }
        }
    }

    func playPrevious() {
        guard !queue.isEmpty else { return }
        consecutiveFailures = 0
        if progress > 3.0 || currentIndex == 0 {
            seek(to: 0)
        } else {
            currentIndex = min(currentIndex - 1, queue.count - 1)
            play(song: queue[currentIndex])
        }
    }

    func pause() {
        player?.pause()
        isPlaying = false
        updateNowPlayingPlaybackState()
    }

    func resume() {
        guard let player = player, player.currentItem != nil else {
            // Nothing loaded (e.g. after a failure stop): reload the current song.
            if let song = currentSong {
                consecutiveFailures = 0
                play(song: song, startTime: progress)
            }
            return
        }
        if player.currentItem?.status == .failed, let song = currentSong {
            consecutiveFailures = 0
            play(song: song, startTime: progress)
            return
        }
        activateAudioSession()
        player.play()
        isPlaying = true
        playbackError = nil
        updateNowPlayingPlaybackState()
    }

    // MARK: - Remote Commands & Now Playing

    private func setupRemoteTransportControls() {
        let commandCenter = MPRemoteCommandCenter.shared()

        commandCenter.playCommand.removeTarget(nil)
        commandCenter.pauseCommand.removeTarget(nil)
        commandCenter.togglePlayPauseCommand.removeTarget(nil)
        commandCenter.nextTrackCommand.removeTarget(nil)
        commandCenter.previousTrackCommand.removeTarget(nil)
        commandCenter.changeShuffleModeCommand.removeTarget(nil)
        commandCenter.changeRepeatModeCommand.removeTarget(nil)
        commandCenter.changePlaybackPositionCommand.removeTarget(nil)

        commandCenter.playCommand.addTarget { [unowned self] _ in
            guard self.currentSong != nil else { return .noActionableNowPlayingItem }
            self.resume()
            return .success
        }
        commandCenter.pauseCommand.addTarget { [unowned self] _ in
            guard self.currentSong != nil else { return .noActionableNowPlayingItem }
            self.pause()
            return .success
        }
        // Wired headphone / some Bluetooth buttons send toggle, not play/pause.
        commandCenter.togglePlayPauseCommand.addTarget { [unowned self] _ in
            guard self.currentSong != nil else { return .noActionableNowPlayingItem }
            if self.isPlaying { self.pause() } else { self.resume() }
            return .success
        }
        commandCenter.nextTrackCommand.addTarget { [unowned self] _ in
            guard !self.queue.isEmpty else { return .noActionableNowPlayingItem }
            self.playNext()
            return .success
        }
        commandCenter.previousTrackCommand.addTarget { [unowned self] _ in
            guard !self.queue.isEmpty else { return .noActionableNowPlayingItem }
            self.playPrevious()
            return .success
        }
        commandCenter.changeShuffleModeCommand.addTarget { [unowned self] event in
            guard let shuffleEvent = event as? MPChangeShuffleModeCommandEvent else { return .commandFailed }
            self.setShuffle(shuffleEvent.shuffleType != .off)
            return .success
        }
        commandCenter.changeRepeatModeCommand.addTarget { [unowned self] event in
            guard let repeatEvent = event as? MPChangeRepeatModeCommandEvent else { return .commandFailed }
            switch repeatEvent.repeatType {
            case .off: self.repeatMode = .off
            case .one: self.repeatMode = .one
            case .all: self.repeatMode = .all
            @unknown default: break
            }
            return .success
        }
        commandCenter.changePlaybackPositionCommand.addTarget { [unowned self] event in
            guard let positionEvent = event as? MPChangePlaybackPositionCommandEvent else { return .commandFailed }
            self.seek(to: positionEvent.positionTime)
            return .success
        }
    }

    private func updateNowPlayingInfo(song: Song) {
        var nowPlayingInfo = [String: Any]()
        nowPlayingInfo[MPMediaItemPropertyTitle] = song.title
        nowPlayingInfo[MPMediaItemPropertyArtist] = song.artist
        if let album = song.album {
            nowPlayingInfo[MPMediaItemPropertyAlbumTitle] = album
        }
        nowPlayingInfo[MPNowPlayingInfoPropertyMediaType] = MPNowPlayingInfoMediaType.audio.rawValue
        nowPlayingInfo[MPMediaItemPropertyPlaybackDuration] = duration
        nowPlayingInfo[MPNowPlayingInfoPropertyElapsedPlaybackTime] = progress
        nowPlayingInfo[MPNowPlayingInfoPropertyPlaybackRate] = isPlaying ? 1.0 : 0.0
        nowPlayingInfo[MPNowPlayingInfoPropertyDefaultPlaybackRate] = 1.0
        if let cached = nowPlayingArtwork, cached.songId == song.id {
            nowPlayingInfo[MPMediaItemPropertyArtwork] = cached.artwork
        }

        MPNowPlayingInfoCenter.default().nowPlayingInfo = nowPlayingInfo
        syncWidget()

        #if os(iOS)
        if nowPlayingArtwork?.songId != song.id,
           let urlString = song.coverArtUrl, let url = URL(string: urlString) {
            let songId = song.id
            URLSession.shared.dataTask(with: url) { [weak self] data, _, _ in
                guard let data = data, let image = UIImage(data: data) else { return }
                let artwork = MPMediaItemArtwork(boundsSize: image.size) { _ in image }
                DispatchQueue.main.async {
                    // The user may have skipped while the artwork was downloading.
                    guard let self = self, self.currentSong?.id == songId else { return }
                    self.nowPlayingArtwork = (songId, artwork)
                    var currentInfo = MPNowPlayingInfoCenter.default().nowPlayingInfo ?? [String: Any]()
                    currentInfo[MPMediaItemPropertyArtwork] = artwork
                    MPNowPlayingInfoCenter.default().nowPlayingInfo = currentInfo
                }
            }.resume()
        }
        #endif
    }

    private func updateNowPlayingPlaybackState() {
        guard currentSong != nil else {
            MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
            syncWidget()
            return
        }
        var nowPlayingInfo = MPNowPlayingInfoCenter.default().nowPlayingInfo ?? [String: Any]()

        nowPlayingInfo[MPMediaItemPropertyPlaybackDuration] = duration
        let elapsed = player?.currentTime().seconds ?? progress
        nowPlayingInfo[MPNowPlayingInfoPropertyElapsedPlaybackTime] = elapsed.isFinite ? elapsed : progress
        nowPlayingInfo[MPNowPlayingInfoPropertyPlaybackRate] = isPlaying ? 1.0 : 0.0

        MPNowPlayingInfoCenter.default().nowPlayingInfo = nowPlayingInfo
        syncWidget()
    }

    /// Sync with the WidgetKit shared App Group (iOS only — the store isn't part of the watch target).
    private func syncWidget() {
        #if os(iOS)
        if let current = currentSong {
            AppGroupStore.shared.syncCurrentSong(
                id: current.id,
                title: current.title,
                artist: current.artist,
                album: current.album,
                duration_ms: current.durationMs ?? 0,
                cover_art_url: current.coverArtUrl,
                isPlaying: isPlaying,
                progress: progress,
                duration: duration
            )
        } else {
            AppGroupStore.shared.clearCurrentSong()
        }
        #endif
    }
}
