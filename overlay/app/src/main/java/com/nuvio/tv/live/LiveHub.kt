package com.nuvio.tv.live

import android.content.Context
import android.os.Build
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.net.URLEncoder
import java.util.UUID
import java.util.concurrent.TimeUnit

/** Route of the Live TV tab (registered by the overlay patch in NuvioNavHost). */
object LiveTv {
    const val ROUTE = "live_tv"
    const val DEFAULT_HUB = "http://192.168.1.48:7020"
}

/** Per-TV settings: where the NAS hub is and what this TV is called. */
class LiveConfig(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences("nuvio_live", Context.MODE_PRIVATE)

    var hubUrl: String
        get() = prefs.getString("hub_url", null)?.trim()?.trimEnd('/').orEmpty()
        set(value) = prefs.edit().putString("hub_url", value.trim().trimEnd('/')).apply()

    var deviceName: String
        get() = prefs.getString("device_name", null)?.takeIf { it.isNotBlank() } ?: defaultName()
        set(value) = prefs.edit().putString("device_name", value.trim()).apply()

    val deviceId: String
        get() = prefs.getString("device_id", null) ?: UUID.randomUUID().toString().also {
            prefs.edit().putString("device_id", it).apply()
        }

    var lastFilter: String
        get() = prefs.getString("filter", "all") ?: "all"
        set(value) = prefs.edit().putString("filter", value).apply()

    val isConfigured: Boolean get() = hubUrl.startsWith("http")

    private fun defaultName(): String = Build.MODEL?.takeIf { it.isNotBlank() } ?: "TV"
}

data class LiveChannel(
    val id: String,
    val name: String,
    val number: Int?,
    val logo: String?,
    val favourite: Boolean,
)

data class LiveProgramme(
    val channelId: String,
    val start: Long,
    val stop: Long,
    val title: String,
    val subtitle: String?,
    val category: String?,
    val image: String?,
)

data class ChannelsResult(val now: Long, val catchupDays: Int, val channels: List<LiveChannel>)

class LiveHubApi(private val baseUrl: String) {
    private val json = "application/json".toMediaType()

    fun liveUrl(channelId: String) = "$baseUrl/play/live/${enc(channelId)}.m3u8"
    fun archiveUrl(channelId: String, begin: Long, end: Long) =
        "$baseUrl/play/archive/${enc(channelId)}/$begin/$end.m3u8"

    fun channels(): ChannelsResult {
        val o = getJson("/api/channels")
        val arr = o.optJSONArray("channels") ?: JSONArray()
        val list = (0 until arr.length()).map { i ->
            val c = arr.getJSONObject(i)
            LiveChannel(
                id = c.getString("id"),
                name = c.optString("name", c.getString("id")),
                number = if (c.isNull("number")) null else c.optInt("number"),
                logo = c.optStringOrNull("logo"),
                favourite = c.optBoolean("favourite", false),
            )
        }
        return ChannelsResult(o.optLong("now", System.currentTimeMillis() / 1000), o.optInt("catchup_days", 7), list)
    }

    /** Programmes overlapping [from, to), keyed by channel. */
    fun guide(from: Long, to: Long): Map<String, List<LiveProgramme>> {
        val o = getJson("/api/guide?from=$from&to=$to")
        val progs = o.optJSONObject("programmes") ?: return emptyMap()
        val out = HashMap<String, List<LiveProgramme>>()
        val keys = progs.keys()
        while (keys.hasNext()) {
            val chan = keys.next()
            val rows = progs.getJSONArray(chan)
            out[chan] = (0 until rows.length()).map { i ->
                val r = rows.getJSONArray(i)
                LiveProgramme(
                    channelId = chan,
                    start = r.getLong(0),
                    stop = r.getLong(1),
                    title = r.optStringOrNull(2) ?: "",
                    subtitle = r.optStringOrNull(3),
                    category = r.optStringOrNull(4),
                    image = r.optStringOrNull(5),
                )
            }
        }
        return out
    }

    fun toggleFavourite(channelId: String): List<String> {
        val o = postJson("/api/favourites/toggle/${enc(channelId)}", JSONObject())
        val arr = o.optJSONArray("favourites") ?: JSONArray()
        return (0 until arr.length()).map { arr.getString(it) }
    }

    /** Long-poll for remote commands. Returns an empty list on timeout. */
    fun poll(id: String, name: String, foreground: Boolean): List<JSONObject> {
        val url = "/tv/poll?id=${enc(id)}&name=${enc(name)}&fg=${if (foreground) 1 else 0}&timeout=25"
        val o = getJson(url, pollClient)
        val arr = o.optJSONArray("commands") ?: return emptyList()
        return (0 until arr.length()).map { arr.getJSONObject(it) }
    }

    fun postState(state: JSONObject) {
        postJson("/tv/state", state)
    }

    private fun getJson(path: String, http: OkHttpClient = client): JSONObject {
        val req = Request.Builder().url(baseUrl + path).get().build()
        http.newCall(req).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw HubException("Hub ${resp.code}: ${body.take(160)}")
            return JSONObject(body)
        }
    }

    private fun postJson(path: String, body: JSONObject): JSONObject {
        val req = Request.Builder().url(baseUrl + path).post(body.toString().toRequestBody(json)).build()
        client.newCall(req).execute().use { resp ->
            val text = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) throw HubException("Hub ${resp.code}: ${text.take(160)}")
            return if (text.isBlank()) JSONObject() else JSONObject(text)
        }
    }

    companion object {
        private val client: OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
            .build()
        private val pollClient: OkHttpClient = client.newBuilder()
            .readTimeout(40, TimeUnit.SECONDS)
            .build()

        private fun enc(v: String): String = URLEncoder.encode(v, "UTF-8").replace("+", "%20")
    }
}

class HubException(message: String) : Exception(message)

internal fun JSONObject.optStringOrNull(key: String): String? =
    if (isNull(key)) null else optString(key).takeIf { it.isNotBlank() }

internal fun JSONArray.optStringOrNull(index: Int): String? =
    if (isNull(index)) null else optString(index).takeIf { it.isNotBlank() }
