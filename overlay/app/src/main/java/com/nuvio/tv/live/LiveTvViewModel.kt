package com.nuvio.tv.live

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

data class FocusTarget(val channelId: String, val time: Long, val token: Long = System.nanoTime())

data class LiveTvUiState(
    val configured: Boolean = false,
    val loading: Boolean = true,
    val error: String? = null,
    val now: Long = System.currentTimeMillis() / 1000,
    val catchupDays: Int = 7,
    val allChannels: List<LiveChannel> = emptyList(),
    val filter: String = "all",
    val windowStart: Long = 0,
    val programmes: Map<String, List<LiveProgramme>> = emptyMap(),
    val focusedProgramme: LiveProgramme? = null,
    val focusedChannel: LiveChannel? = null,
    val pendingFocus: FocusTarget? = null,
    val message: String? = null,
) {
    val channels: List<LiveChannel>
        get() = if (filter == "fav") allChannels.filter { it.favourite } else allChannels
    val windowEnd: Long get() = windowStart + LiveTvViewModel.WINDOW
    val minWindowStart: Long get() = LiveTvViewModel.align(now - catchupDays * 86_400L)
    val maxWindowStart: Long get() = LiveTvViewModel.align(now + 2 * 86_400L)
}

class LiveTvViewModel(app: Application) : AndroidViewModel(app) {
    companion object {
        const val WINDOW = 3 * 3600L          // visible span of the grid
        const val STEP = 1800L                // left/right past the edge scrolls 30 min
        private const val LOAD_BEFORE = 6 * 3600L
        private const val LOAD_AFTER = 9 * 3600L
        fun align(t: Long): Long = t - Math.floorMod(t, STEP)
    }

    val config = LiveConfig(app)
    private val _state = MutableStateFlow(LiveTvUiState(configured = config.isConfigured, filter = config.lastFilter))
    val state: StateFlow<LiveTvUiState> = _state.asStateFlow()

    private val store = HashMap<String, java.util.TreeMap<Long, LiveProgramme>>()
    private var loadedFrom = Long.MAX_VALUE
    private var loadedTo = Long.MIN_VALUE
    private var loadJob: Job? = null
    private var firstLoad = true

    init {
        if (config.isConfigured) start()
    }

    private fun api() = LiveHubApi(config.hubUrl)

    private fun start() {
        viewModelScope.launch {
            while (isActive) {
                refreshChannels()
                delay(5 * 60_000L)
            }
        }
        viewModelScope.launch {
            while (isActive) {
                delay(30_000L)
                _state.update { it.copy(now = System.currentTimeMillis() / 1000) }
            }
        }
    }

    fun saveSettings(hubUrl: String, name: String) {
        config.hubUrl = hubUrl
        config.deviceName = name
        val wasConfigured = _state.value.configured
        _state.update { it.copy(configured = config.isConfigured, error = null) }
        store.clear(); loadedFrom = Long.MAX_VALUE; loadedTo = Long.MIN_VALUE
        if (config.isConfigured && !wasConfigured) start() else viewModelScope.launch { refreshChannels() }
    }

    private suspend fun refreshChannels() {
        try {
            val res = withContext(Dispatchers.IO) { api().channels() }
            _state.update { s ->
                val ws = if (s.windowStart == 0L) align(res.now - 1800) else s.windowStart
                s.copy(
                    loading = false, error = null, now = res.now, catchupDays = res.catchupDays,
                    allChannels = res.channels, windowStart = ws,
                )
            }
            ensureLoaded(force = true)
            if (firstLoad) {
                firstLoad = false
                _state.value.channels.firstOrNull()?.let { requestFocus(it.id, _state.value.now) }
            }
        } catch (e: Exception) {
            _state.update { it.copy(loading = false, error = "Can't reach the NAS hub at ${config.hubUrl} (${e.message})") }
        }
    }

    private fun ensureLoaded(force: Boolean = false) {
        val s = _state.value
        val needFrom = s.windowStart - 3600
        val needTo = s.windowEnd + 3600
        if (!force && needFrom >= loadedFrom && needTo <= loadedTo) {
            publish(); return
        }
        val from = s.windowStart - LOAD_BEFORE
        val to = s.windowEnd + LOAD_AFTER
        loadJob?.cancel()
        loadJob = viewModelScope.launch {
            try {
                val got = withContext(Dispatchers.IO) { api().guide(from, to) }
                got.forEach { (chan, list) ->
                    val m = store.getOrPut(chan) { java.util.TreeMap() }
                    // drop what we had in this range, then add fresh rows
                    m.subMap(from, to).clear()
                    list.forEach { m[it.start] = it }
                }
                if (force) { loadedFrom = from; loadedTo = to } else {
                    loadedFrom = minOf(loadedFrom, from); loadedTo = maxOf(loadedTo, to)
                }
                publish()
            } catch (e: Exception) {
                _state.update { it.copy(message = "Guide didn't load: ${e.message}") }
            }
        }
    }

    private fun publish() {
        val s = _state.value
        val lo = s.windowStart - 12 * 3600
        val hi = s.windowEnd + 12 * 3600
        val visible = store.mapValues { (_, m) ->
            m.subMap(lo, hi).values.filter { it.stop > s.windowStart && it.start < s.windowEnd }
        }
        _state.update { it.copy(programmes = visible) }
    }

    fun shiftWindow(by: Long, focusChannel: String?, focusTime: Long?) {
        _state.update { s ->
            val ws = (s.windowStart + by).coerceIn(s.minWindowStart, s.maxWindowStart)
            s.copy(windowStart = ws)
        }
        if (focusChannel != null && focusTime != null) requestFocus(focusChannel, focusTime)
        ensureLoaded()
    }

    fun jumpToNow() {
        val s = _state.value
        _state.update { it.copy(windowStart = align(s.now - 1800)) }
        (s.focusedChannel ?: s.channels.firstOrNull())?.let { requestFocus(it.id, s.now) }
        ensureLoaded()
    }

    fun jumpDays(days: Int) {
        val s = _state.value
        val ws = (s.windowStart + days * 86_400L).coerceIn(s.minWindowStart, s.maxWindowStart)
        _state.update { it.copy(windowStart = ws) }
        (s.focusedChannel ?: s.channels.firstOrNull())?.let { requestFocus(it.id, ws + 60) }
        ensureLoaded()
    }

    fun setFilter(filter: String) {
        config.lastFilter = filter
        _state.update { it.copy(filter = filter) }
        _state.value.channels.firstOrNull()?.let { requestFocus(it.id, maxOf(_state.value.windowStart + 60, minOf(_state.value.now, _state.value.windowEnd - 60))) }
    }

    fun requestFocus(channelId: String, time: Long) {
        _state.update { it.copy(pendingFocus = FocusTarget(channelId, time)) }
    }

    fun focusHandled(target: FocusTarget) {
        _state.update { if (it.pendingFocus == target) it.copy(pendingFocus = null) else it }
    }

    fun onFocused(channel: LiveChannel, programme: LiveProgramme?) {
        _state.update { it.copy(focusedChannel = channel, focusedProgramme = programme) }
    }

    fun toggleFavourite(channel: LiveChannel) {
        viewModelScope.launch {
            try {
                val favs = withContext(Dispatchers.IO) { api().toggleFavourite(channel.id) }.toSet()
                _state.update { s ->
                    s.copy(
                        allChannels = s.allChannels.map { it.copy(favourite = it.id in favs) },
                        focusedChannel = s.focusedChannel?.let { it.copy(favourite = it.id in favs) },
                        message = if (channel.id in favs) "★ ${channel.name} added to favourites" else "${channel.name} removed from favourites",
                    )
                }
            } catch (e: Exception) {
                _state.update { it.copy(message = "Couldn't change favourites: ${e.message}") }
            }
        }
    }

    fun clearMessage() = _state.update { it.copy(message = null) }

    fun liveUrl(channel: LiveChannel) = api().liveUrl(channel.id)
    fun archiveUrl(p: LiveProgramme, end: Long) = api().archiveUrl(p.channelId, p.start, end)
}
