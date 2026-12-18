package com.nuvio.tv.live

import android.widget.Toast
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.tv.material3.Border
import androidx.tv.material3.ClickableSurfaceDefaults
import androidx.tv.material3.ExperimentalTvMaterial3Api
import androidx.tv.material3.Surface
import androidx.tv.material3.Text
import coil3.compose.AsyncImage
import com.nuvio.tv.ui.navigation.Screen
import com.nuvio.tv.ui.theme.NuvioTheme
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

private val CHANNEL_W = 190.dp
private val ROW_H = 58.dp
private val RULER_H = 26.dp

private fun hm(t: Long): String = SimpleDateFormat("HH:mm", Locale.getDefault()).format(Date(t * 1000))
private fun dayName(t: Long, now: Long): String {
    val day = SimpleDateFormat("yyyyMMdd", Locale.getDefault())
    val a = day.format(Date(t * 1000))
    return when (a) {
        day.format(Date(now * 1000)) -> "Today"
        day.format(Date((now - 86_400) * 1000)) -> "Yesterday"
        day.format(Date((now + 86_400) * 1000)) -> "Tomorrow"
        else -> SimpleDateFormat("EEEE d MMM", Locale.getDefault()).format(Date(t * 1000))
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
fun LiveTvScreen(onPlay: (String) -> Unit) {
    val vm: LiveTvViewModel = viewModel()
    val s by vm.state.collectAsStateWithLifecycle()
    val context = LocalContext.current
    var showSettings by remember { mutableStateOf(!vm.config.isConfigured) }

    LaunchedEffect(s.message) {
        s.message?.let {
            Toast.makeText(context, it, Toast.LENGTH_SHORT).show()
            vm.clearMessage()
        }
    }

    fun play(channel: LiveChannel, p: LiveProgramme?, fromStart: Boolean) {
        val now = s.now
        when {
            p != null && p.start > now ->
                Toast.makeText(context, "${p.title} starts at ${hm(p.start)}", Toast.LENGTH_SHORT).show()
            p != null && (p.stop <= now || fromStart) -> {
                val end = minOf(p.stop, now)
                LiveRemote.remoteNowPlaying = null
                onPlay(
                    Screen.Player.createRoute(
                        streamUrl = vm.archiveUrl(p, end),
                        title = p.title.ifBlank { channel.name },
                        streamName = "${channel.name} · ${dayName(p.start, now)} ${hm(p.start)}",
                        poster = p.image ?: channel.logo,
                        addonName = "Live TV",
                    )
                )
            }
            else -> {
                LiveRemote.remoteNowPlaying = null
                onPlay(
                    Screen.Player.createRoute(
                        streamUrl = vm.liveUrl(channel),
                        title = channel.name,
                        streamName = p?.title?.takeIf { it.isNotBlank() } ?: "Live",
                        contentType = "channel",
                        poster = channel.logo,
                        addonName = "Live TV",
                    )
                )
            }
        }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .background(NuvioTheme.colors.Background)
            .padding(start = 24.dp, end = 24.dp, top = 18.dp)
    ) {
        Header(s, vm, onSettings = { showSettings = true })
        Spacer(Modifier.height(10.dp))
        InfoPanel(s)
        Spacer(Modifier.height(10.dp))
        when {
            !s.configured -> CenterNote("Set the NAS hub address with ⚙ to load the guide.")
            s.loading -> CenterNote("Loading channels…")
            s.error != null && s.allChannels.isEmpty() -> CenterNote(s.error ?: "")
            s.channels.isEmpty() && s.filter == "fav" ->
                CenterNote("No favourites yet. In All, move to a channel, press Up and pick ☆ Add.")
            else -> Grid(s, vm, ::play)
        }
    }

    if (showSettings) {
        SettingsDialog(
            hub = vm.config.hubUrl.ifBlank { LiveTv.DEFAULT_HUB },
            name = vm.config.deviceName,
            onDismiss = { showSettings = false },
            onSave = { hub, name ->
                vm.saveSettings(hub, name)
                showSettings = false
            },
        )
    }
}

@Composable
private fun CenterNote(text: String) {
    Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
        Text(text, color = NuvioTheme.colors.TextSecondary, fontSize = 18.sp)
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
private fun Header(s: LiveTvUiState, vm: LiveTvViewModel, onSettings: () -> Unit) {
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("Live TV", color = NuvioTheme.colors.TextPrimary, fontSize = 26.sp, fontWeight = FontWeight.Bold)
        Spacer(Modifier.width(14.dp))
        Chip("All", selected = s.filter == "all") { vm.setFilter("all") }
        Chip("★ Favourites", selected = s.filter == "fav") { vm.setFilter("fav") }
        Spacer(Modifier.width(14.dp))
        Chip("◀ Day", enabled = s.windowStart > s.minWindowStart) { vm.jumpDays(-1) }
        Chip("Now") { vm.jumpToNow() }
        Chip("Day ▶") { vm.jumpDays(1) }
        s.focusedChannel?.let { fc ->
            Spacer(Modifier.width(14.dp))
            Chip(if (fc.favourite) "★ ${fc.name}" else "☆ Add ${fc.name}") { vm.toggleFavourite(fc) }
        }
        Spacer(Modifier.weight(1f))
        if (s.windowStart > 0) {
            Text(
                dayName(s.windowStart, s.now),
                color = NuvioTheme.colors.TextSecondary, fontSize = 16.sp,
            )
        }
        Chip("⚙", onClick = onSettings)
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
private fun Chip(label: String, selected: Boolean = false, enabled: Boolean = true, onClick: () -> Unit) {
    val shape = RoundedCornerShape(50)
    Surface(
        onClick = onClick,
        enabled = enabled,
        shape = ClickableSurfaceDefaults.shape(shape),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = if (selected) NuvioTheme.colors.Secondary else NuvioTheme.colors.BackgroundCard,
            focusedContainerColor = NuvioTheme.colors.Secondary,
            contentColor = if (selected) NuvioTheme.colors.OnSecondary else NuvioTheme.colors.TextPrimary,
            focusedContentColor = NuvioTheme.colors.OnSecondary,
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1.05f),
    ) {
        Text(label, fontSize = 15.sp, modifier = Modifier.padding(horizontal = 14.dp, vertical = 6.dp))
    }
}

@Composable
private fun InfoPanel(s: LiveTvUiState) {
    val p = s.focusedProgramme
    val c = s.focusedChannel
    Row(Modifier.fillMaxWidth().height(96.dp), verticalAlignment = Alignment.CenterVertically) {
        val image = p?.image ?: c?.logo
        Box(
            Modifier.size(width = 170.dp, height = 96.dp).clip(RoundedCornerShape(8.dp))
                .background(NuvioTheme.colors.BackgroundCard)
        ) {
            if (image != null) {
                AsyncImage(model = image, contentDescription = null, contentScale = ContentScale.Crop,
                    modifier = Modifier.fillMaxSize())
            }
        }
        Spacer(Modifier.width(16.dp))
        Column(Modifier.weight(1f)) {
            Text(
                p?.title?.ifBlank { null } ?: c?.name ?: "",
                color = NuvioTheme.colors.TextPrimary, fontSize = 22.sp, fontWeight = FontWeight.SemiBold,
                maxLines = 1, overflow = TextOverflow.Ellipsis,
            )
            if (p != null && c != null) {
                val state = when {
                    p.start <= s.now && s.now < p.stop -> "On now · OK to watch live, hold OK to watch from the start"
                    p.stop <= s.now -> "Catch-up · OK to watch"
                    else -> "Coming up"
                }
                Text(
                    "${c.name} · ${dayName(p.start, s.now)} ${hm(p.start)}–${hm(p.stop)} · $state",
                    color = NuvioTheme.colors.TextSecondary, fontSize = 15.sp, maxLines = 1,
                )
                listOfNotNull(p.subtitle, p.category).joinToString(" · ").takeIf { it.isNotBlank() }?.let {
                    Text(it, color = NuvioTheme.colors.TextSecondary, fontSize = 15.sp, maxLines = 2,
                        overflow = TextOverflow.Ellipsis)
                }
            } else if (c != null) {
                Text("${c.name} · OK to watch live", color = NuvioTheme.colors.TextSecondary, fontSize = 15.sp)
            }
        }
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
private fun Grid(
    s: LiveTvUiState,
    vm: LiveTvViewModel,
    play: (LiveChannel, LiveProgramme?, Boolean) -> Unit,
) {
    Column(Modifier.fillMaxSize()) {
        // time ruler
        Row(Modifier.fillMaxWidth().height(RULER_H)) {
            Spacer(Modifier.width(CHANNEL_W))
            BoxWithConstraints(Modifier.weight(1f).fillMaxHeight()) {
                val perSec = maxWidth / LiveTvViewModel.WINDOW.toFloat()
                var t = s.windowStart
                while (t < s.windowEnd) {
                    Text(
                        hm(t), color = NuvioTheme.colors.TextSecondary, fontSize = 13.sp,
                        modifier = Modifier.offset(x = perSec * (t - s.windowStart).toFloat() + 4.dp),
                    )
                    t += LiveTvViewModel.STEP
                }
            }
        }
        LazyColumn(
            modifier = Modifier.fillMaxSize(),
            verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            items(s.channels, key = { it.id }) { channel ->
                ChannelRow(channel, s.programmes[channel.id].orEmpty(), s, vm, play)
            }
            item { Spacer(Modifier.height(40.dp)) }
        }
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
private fun ChannelRow(
    channel: LiveChannel,
    progs: List<LiveProgramme>,
    s: LiveTvUiState,
    vm: LiveTvViewModel,
    play: (LiveChannel, LiveProgramme?, Boolean) -> Unit,
) {
    Row(Modifier.fillMaxWidth().height(ROW_H)) {
        // channel label (not focusable: Left in the grid scrolls back through catch-up)
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.width(CHANNEL_W - 6.dp).fillMaxHeight().clip(RoundedCornerShape(6.dp))
                .background(NuvioTheme.colors.BackgroundCard).padding(horizontal = 8.dp),
        ) {
            Box(Modifier.size(width = 54.dp, height = 36.dp), contentAlignment = Alignment.Center) {
                if (channel.logo != null) {
                    AsyncImage(model = channel.logo, contentDescription = channel.name,
                        contentScale = ContentScale.Fit, modifier = Modifier.fillMaxSize())
                }
            }
            Spacer(Modifier.width(8.dp))
            Column {
                Text(
                    (channel.number?.let { "$it  " } ?: "") + (if (channel.favourite) "★" else ""),
                    fontSize = 12.sp, color = NuvioTheme.colors.TextSecondary,
                )
                Text(channel.name, fontSize = 15.sp, maxLines = 1, overflow = TextOverflow.Ellipsis,
                    color = NuvioTheme.colors.TextPrimary)
            }
        }
        Spacer(Modifier.width(6.dp))
        BoxWithConstraints(Modifier.weight(1f).fillMaxHeight()) {
            val perSec = maxWidth / LiveTvViewModel.WINDOW.toFloat()
            val ws = s.windowStart
            val we = s.windowEnd
            val visible = progs.filter { it.stop > ws && it.start < we && minOf(it.stop, we) - maxOf(it.start, ws) >= 60 }
            if (visible.isEmpty()) {
                Cell(
                    modifier = Modifier.fillMaxSize(),
                    pending = s.pendingFocus?.takeIf { it.channelId == channel.id },
                    onFocusHandled = vm::focusHandled,
                    onClick = { play(channel, null, false) },
                    onFocus = { vm.onFocused(channel, null) },
                    onEdge = { right ->
                        vm.shiftWindow(if (right) LiveTvViewModel.STEP else -LiveTvViewModel.STEP, channel.id,
                            if (right) we + 60 else ws - 60)
                        true
                    },
                ) {
                    Text("No guide information · OK to watch live", fontSize = 14.sp,
                        color = NuvioTheme.colors.TextSecondary, modifier = Modifier.padding(horizontal = 10.dp))
                }
            }
            visible.forEach { p ->
                val x0 = maxOf(p.start, ws)
                val x1 = minOf(p.stop, we)
                val onNow = p.start <= s.now && s.now < p.stop
                val past = p.stop <= s.now
                Cell(
                    modifier = Modifier
                        .offset(x = perSec * (x0 - ws).toFloat())
                        .width(perSec * (x1 - x0).toFloat() - 3.dp)
                        .fillMaxHeight(),
                    highlight = onNow,
                    dim = !onNow && !past,
                    pending = s.pendingFocus?.takeIf {
                        it.channelId == channel.id && it.time >= p.start && it.time < p.stop
                    },
                    onFocusHandled = vm::focusHandled,
                    onClick = { play(channel, p, false) },
                    onLongClick = { play(channel, p, true) },
                    onFocus = { vm.onFocused(channel, p) },
                    onEdge = { right ->
                        when {
                            right && p.stop >= we && ws < s.maxWindowStart -> {
                                vm.shiftWindow(LiveTvViewModel.STEP, channel.id, maxOf(we, p.stop) + 1); true
                            }
                            !right && p.start <= ws && ws > s.minWindowStart -> {
                                vm.shiftWindow(-LiveTvViewModel.STEP, channel.id, minOf(ws, p.start) - 1); true
                            }
                            else -> false
                        }
                    },
                ) {
                    Column(Modifier.padding(horizontal = 8.dp, vertical = 4.dp)) {
                        Text(
                            (if (p.start < ws) "‹ " else "") + p.title.ifBlank { "—" },
                            fontSize = 14.sp, maxLines = 1, overflow = TextOverflow.Ellipsis,
                            fontWeight = if (onNow) FontWeight.SemiBold else FontWeight.Normal,
                        )
                        Text("${hm(p.start)}–${hm(p.stop)}", fontSize = 12.sp, maxLines = 1,
                            color = NuvioTheme.colors.TextSecondary)
                    }
                }
            }
            // "now" marker
            if (s.now in ws until we) {
                Box(
                    Modifier.offset(x = perSec * (s.now - ws).toFloat()).width(2.dp).fillMaxHeight()
                        .background(Color(0xFFE53935))
                )
            }
        }
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
private fun Cell(
    modifier: Modifier,
    highlight: Boolean = false,
    dim: Boolean = false,
    pending: FocusTarget? = null,
    onFocusHandled: (FocusTarget) -> Unit = {},
    onClick: () -> Unit,
    onLongClick: (() -> Unit)? = null,
    onFocus: () -> Unit,
    onEdge: ((right: Boolean) -> Boolean)? = null,
    content: @Composable () -> Unit,
) {
    val requester = remember { FocusRequester() }
    LaunchedEffect(pending) {
        if (pending != null) {
            runCatching { requester.requestFocus() }
            onFocusHandled(pending)
        }
    }
    val shape = RoundedCornerShape(6.dp)
    Surface(
        onClick = onClick,
        onLongClick = onLongClick,
        modifier = modifier
            .focusRequester(requester)
            .onFocusChanged { if (it.isFocused) onFocus() }
            .onPreviewKeyEvent { e ->
                if (onEdge == null || e.type != KeyEventType.KeyDown) return@onPreviewKeyEvent false
                when (e.key) {
                    Key.DirectionRight -> onEdge(true)
                    Key.DirectionLeft -> onEdge(false)
                    else -> false
                }
            },
        shape = ClickableSurfaceDefaults.shape(shape),
        colors = ClickableSurfaceDefaults.colors(
            containerColor = when {
                highlight -> NuvioTheme.colors.BackgroundElevated
                else -> NuvioTheme.colors.BackgroundCard
            },
            focusedContainerColor = NuvioTheme.colors.Secondary,
            contentColor = if (dim) NuvioTheme.colors.TextSecondary else NuvioTheme.colors.TextPrimary,
            focusedContentColor = NuvioTheme.colors.OnSecondary,
        ),
        border = ClickableSurfaceDefaults.border(
            border = if (highlight) Border(BorderStroke(1.dp, Color(0x66E53935)), shape = shape) else Border.None,
            focusedBorder = Border(BorderStroke(2.dp, NuvioTheme.colors.TextPrimary), shape = shape),
        ),
        scale = ClickableSurfaceDefaults.scale(focusedScale = 1f),
    ) {
        Box(Modifier.fillMaxSize(), contentAlignment = Alignment.CenterStart) { content() }
    }
}

@OptIn(ExperimentalTvMaterial3Api::class)
@Composable
private fun SettingsDialog(hub: String, name: String, onDismiss: () -> Unit, onSave: (String, String) -> Unit) {
    var hubText by remember { mutableStateOf(hub) }
    var nameText by remember { mutableStateOf(name) }
    Dialog(onDismissRequest = onDismiss) {
        Column(
            Modifier.width(520.dp).clip(RoundedCornerShape(14.dp))
                .background(NuvioTheme.colors.BackgroundElevated).padding(24.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text("Live TV settings", fontSize = 22.sp, fontWeight = FontWeight.Bold, color = NuvioTheme.colors.TextPrimary)
            Text("NAS hub address", fontSize = 14.sp, color = NuvioTheme.colors.TextSecondary)
            Field(hubText) { hubText = it }
            Text("This TV's name (shown in Home Assistant)", fontSize = 14.sp, color = NuvioTheme.colors.TextSecondary)
            Field(nameText) { nameText = it }
            Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                Chip("Save") { onSave(hubText.trim(), nameText.trim()) }
                Chip("Cancel", onClick = onDismiss)
            }
        }
    }
}

@Composable
private fun Field(value: String, onChange: (String) -> Unit) {
    var focused by remember { mutableStateOf(false) }
    BasicTextField(
        value = value,
        onValueChange = onChange,
        singleLine = true,
        textStyle = TextStyle(color = NuvioTheme.colors.TextPrimary, fontSize = 18.sp),
        cursorBrush = SolidColor(NuvioTheme.colors.TextPrimary),
        modifier = Modifier
            .fillMaxWidth()
            .onFocusChanged { focused = it.isFocused }
            .clip(RoundedCornerShape(8.dp))
            .background(if (focused) NuvioTheme.colors.Secondary.copy(alpha = 0.35f) else NuvioTheme.colors.BackgroundCard)
            .padding(horizontal = 12.dp, vertical = 10.dp),
    )
}
