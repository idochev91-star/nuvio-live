package com.nuvio.tv.live

import android.content.Context
import android.util.Log
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.DisposableEffect
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import androidx.navigation.NavHostController
import com.nuvio.tv.ui.navigation.Screen
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import org.json.JSONObject

/**
 * Remote control from Home Assistant, via the NAS hub.
 *
 * The app long-polls the hub; commands are queued in-app and only executed while the
 * activity is visible, so a command that arrives while Nuvio is in the background runs
 * the moment Home Assistant brings it to the front.
 */
object LiveRemote {
    private const val TAG = "NuvioLiveRemote"
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var pollJob: Job? = null
    internal val commands = Channel<JSONObject>(capacity = 8, onBufferOverflow = BufferOverflow.DROP_OLDEST)

    @Volatile var foreground: Boolean = false
        private set
    @Volatile private var lastState: JSONObject = JSONObject()
    /** Metadata of the last play started by a remote command, used for richer state reports. */
    @Volatile internal var remoteNowPlaying: JSONObject? = null

    fun start(context: Context) {
        if (pollJob?.isActive == true) return
        val config = LiveConfig(context)
        pollJob = scope.launch {
            var backoff = 2_000L
            while (isActive) {
                if (!config.isConfigured) {
                    delay(10_000)
                    continue
                }
                try {
                    val api = LiveHubApi(config.hubUrl)
                    val got = api.poll(config.deviceId, config.deviceName, foreground)
                    got.forEach { commands.trySend(it) }
                    backoff = 2_000L
                } catch (e: Exception) {
                    Log.d(TAG, "poll failed: ${e.message}")
                    delay(backoff)
                    backoff = (backoff * 2).coerceAtMost(30_000L)
                }
            }
        }
    }

    fun setForeground(context: Context, value: Boolean) {
        foreground = value
        report(context, lastState)
    }

    fun report(context: Context, state: JSONObject) {
        lastState = state
        val config = LiveConfig(context)
        if (!config.isConfigured) return
        val body = JSONObject(state.toString())
            .put("id", config.deviceId)
            .put("name", config.deviceName)
            .put("foreground", foreground)
        scope.launch {
            runCatching { LiveHubApi(config.hubUrl).postState(body) }
                .onFailure { Log.d(TAG, "state report failed: ${it.message}") }
        }
    }
}

/**
 * Hooked into MainActivity next to the NavController: starts the poll loop, executes commands,
 * and reports what is on screen.
 */
@Composable
fun LiveRemoteEffect(navController: NavHostController) {
    val context = LocalContext.current.applicationContext
    val lifecycleOwner = LocalLifecycleOwner.current

    DisposableEffect(lifecycleOwner) {
        LiveRemote.start(context)
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_RESUME -> LiveRemote.setForeground(context, true)
                Lifecycle.Event.ON_PAUSE -> LiveRemote.setForeground(context, false)
                else -> Unit
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    LaunchedEffect(navController, lifecycleOwner) {
        lifecycleOwner.repeatOnLifecycle(Lifecycle.State.RESUMED) {
            for (cmd in LiveRemote.commands) {
                runCatching { execute(navController, LiveConfig(context), cmd) }
                    .onFailure { Log.w("NuvioLiveRemote", "command failed: $cmd", it) }
            }
        }
    }

    LaunchedEffect(navController) {
        navController.currentBackStackEntryFlow.collect { entry ->
            val route = entry.destination.route.orEmpty()
            val args = entry.arguments
            val state = JSONObject()
            when {
                route.startsWith("player/") -> {
                    val remote = LiveRemote.remoteNowPlaying
                    val title = args?.getString("title")
                    if (remote != null && remote.optString("title") == title) {
                        state.put("screen", "player")
                        listOf("kind", "title", "subtitle", "image", "channel", "content_id").forEach { k ->
                            remote.optStringOrNull(k)?.let { state.put(k, it) }
                        }
                    } else {
                        state.put("screen", "player")
                        state.put("kind", args?.getString("contentType") ?: "video")
                        title?.let { state.put("title", it) }
                        (args?.getString("episodeTitle") ?: args?.getString("streamName"))
                            ?.takeIf { it.isNotBlank() }?.let { state.put("subtitle", it) }
                        (args?.getString("poster") ?: args?.getString("backdrop"))
                            ?.takeIf { it.isNotBlank() }?.let { state.put("image", it) }
                        args?.getString("contentId")?.takeIf { it.isNotBlank() }?.let { state.put("content_id", it) }
                    }
                }
                route.startsWith("stream/") -> {
                    state.put("screen", "finding_stream")
                    args?.getString("title")?.let { state.put("title", it) }
                }
                route.startsWith("detail/") -> state.put("screen", "detail")
                route == LiveTv.ROUTE -> state.put("screen", "live_tv")
                route == Screen.Home.route -> state.put("screen", "home")
                else -> state.put("screen", route.substringBefore('/').substringBefore('?'))
            }
            LiveRemote.report(context, state)
        }
    }
}

private fun execute(nav: NavHostController, config: LiveConfig, cmd: JSONObject) {
    val type = cmd.optString("type")
    val clearToHome: androidx.navigation.NavOptionsBuilder.() -> Unit = {
        popUpTo(Screen.Home.route) { inclusive = false }
    }
    when (type) {
        "home" -> nav.navigate(Screen.Home.route) { popUpTo(Screen.Home.route) { inclusive = true } }
        "live_tv" -> nav.navigate(LiveTv.ROUTE, clearToHome)
        "back" -> nav.popBackStack()
        "live", "archive" -> {
            if (!config.isConfigured) return
            val api = LiveHubApi(config.hubUrl)
            val channel = cmd.getString("channel")
            val url = if (type == "live") api.liveUrl(channel)
            else api.archiveUrl(channel, cmd.getLong("begin"), cmd.getLong("end"))
            val title = cmd.optStringOrNull("title") ?: channel
            LiveRemote.remoteNowPlaying = JSONObject()
                .put("kind", type)
                .put("title", title)
                .put("channel", channel)
                .putOpt("subtitle", cmd.optStringOrNull("subtitle"))
                .putOpt("image", cmd.optStringOrNull("image"))
            nav.navigate(
                Screen.Player.createRoute(
                    streamUrl = url,
                    title = title,
                    streamName = cmd.optStringOrNull("subtitle") ?: "Live TV",
                    contentType = if (type == "live") "channel" else null,
                    poster = cmd.optStringOrNull("image"),
                    addonName = "Live TV",
                ),
                clearToHome,
            )
        }
        "stream" -> {
            val contentType = cmd.optString("contentType", "movie")
            val title = cmd.optStringOrNull("title") ?: cmd.getString("contentId")
            LiveRemote.remoteNowPlaying = null
            nav.navigate(
                Screen.Stream.createRoute(
                    videoId = cmd.getString("videoId"),
                    contentType = contentType,
                    title = title,
                    poster = cmd.optStringOrNull("poster"),
                    backdrop = cmd.optStringOrNull("backdrop"),
                    logo = cmd.optStringOrNull("logo"),
                    season = if (cmd.has("season")) cmd.optInt("season") else null,
                    episode = if (cmd.has("episode")) cmd.optInt("episode") else null,
                    episodeName = cmd.optStringOrNull("episodeTitle"),
                    year = cmd.optStringOrNull("year"),
                    contentId = cmd.optStringOrNull("contentId"),
                    contentName = title,
                    returnToDetailOnBack = false,
                    returnToHomeOnBack = false,
                ),
                clearToHome,
            )
        }
        else -> Log.d("NuvioLiveRemote", "ignored command $type")
    }
}
