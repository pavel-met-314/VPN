package com.familyvpn.poc

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.animation.ObjectAnimator
import android.animation.ValueAnimator
import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.res.Configuration
import android.content.pm.PackageManager
import android.graphics.drawable.GradientDrawable
import android.net.VpnService
import android.os.Build
import android.os.Bundle
import android.text.InputType
import android.text.SpannableString
import android.text.Spanned
import android.text.method.PasswordTransformationMethod
import android.text.style.ForegroundColorSpan
import android.view.ViewGroup
import android.view.Gravity
import android.view.View
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.CheckBox
import android.widget.Chronometer
import android.widget.EditText
import android.widget.FrameLayout
import android.view.HapticFeedbackConstants
import android.widget.ImageButton
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import io.nekohasekai.libbox.Libbox
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean

internal object ClientOperations {
    val busy = AtomicBoolean(false)
    val initialized = AtomicBoolean(false)
    @Volatile var message = R.string.profile_ready
    @Volatile var error: Throwable? = null
}

class MainActivity : Activity() {
    private lateinit var ui: UiKit
    private lateinit var stateView: TextView
    private lateinit var profileView: TextView
    private lateinit var portalUrlField: EditText
    private lateinit var usernameField: EditText
    private lateinit var passwordField: EditText
    private lateinit var loginStateView: TextView
    private lateinit var pingButton: Button
    private lateinit var primaryRoute: Button
    private lateinit var reserveRoute: Button
    private lateinit var homeScreen: LinearLayout
    private lateinit var profileScreen: LinearLayout
    private lateinit var homeTitle: View
    private lateinit var screenScroll: ScrollView
    private lateinit var profileButton: Button
    private lateinit var powerButton: ImageButton
    private lateinit var powerGlow: View
    private lateinit var powerAction: TextView
    private lateinit var sessionTimer: Chronometer
    private var powerPulse: ObjectAnimator? = null
    private var updateDialog: AlertDialog? = null
    private var updatePromptResumed = false
    private val updatePermissionRequest = 2405
    private var screenStarted = false
    private var wasRunning = false
    private var showingProfile = false
    private lateinit var reconnectButton: Button
    private lateinit var syncButton: Button
    private lateinit var signInButton: Button
    private lateinit var signOutButton: Button
    private var pilotModeSwitch: CheckBox? = null
    private val importRequest = 1001
    private val vpnRequest = 1002
    private var appearance = ""
    private val stateReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == UpdateRepository.ACTION_CHANGED) showUpdatePrompt() else refresh()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        showingProfile = savedInstanceState?.getBoolean("showingProfile") == true
        render()
        val savedPortal = getPreferences(MODE_PRIVATE).getString("last_verified_portal", null)
            ?: runCatching { SecureClientStore.load(this)?.portalUrl }.getOrNull()
        portalUrlField.setText(savedInstanceState?.getString("portal") ?: displayPortal(savedPortal))
        usernameField.setText(savedInstanceState?.getString("username")
            ?: runCatching { SecureClientStore.load(this)?.username }.getOrNull())
        if (ClientOperations.initialized.compareAndSet(false, true)) syncSavedProfile()
    }

    private fun displayPortal(address: String?): String? = when (address?.trimEnd('/')) {
        "https://2.26.9.208", "https://2.26.9.208:8443",
        "https://2.26.9.208.sslip.io", "https://2.26.9.208.sslip.io:8443" ->
            "https://portal.191.44.61.49.sslip.io"
        else -> address
    }

    private fun render() {
        powerPulse?.cancel()
        powerPulse = null
        val portal = if (::portalUrlField.isInitialized) portalUrlField.text.toString() else ""
        val username = if (::usernameField.isInitialized) usernameField.text.toString() else ""
        ui = UiKit(this)
        appearance = AppPreferences.language(this) + AppPreferences.theme(this) + ui.dark
        val title = ui.line()
        val branding = ui.column()
        val name = SpannableString("Family VPN").apply {
            setSpan(ForegroundColorSpan(ui.accent), 7, length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
        branding.addView(ui.text("", 34f, true).apply { text = name }, ui.params(4))
        branding.addView(ui.text(ui.s(R.string.tagline), 15f).apply { setTextColor(ui.secondary) }, ui.params(0))
        title.addView(branding, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        title.addView(ui.iconButton(R.drawable.ic_settings, ui.s(R.string.settings)) {
            startActivity(Intent(this, SettingsActivity::class.java))
        },
            LinearLayout.LayoutParams(ui.dp(50), ui.dp(52)).apply { leftMargin = ui.dp(8) })
        val (layout, scroll) = ui.root(title)
        homeTitle = title
        screenScroll = scroll
        homeScreen = ui.column().also { layout.addView(it, ui.params(0)) }
        profileScreen = ui.column().also { layout.addView(it, ui.params(0)) }
        val profileHeader = ui.line()
        profileHeader.addView(ui.iconButton(R.drawable.ic_back, ui.s(R.string.back)) { showProfile(false) },
            LinearLayout.LayoutParams(ui.dp(48), ui.dp(48)))
        profileHeader.addView(ui.text(ui.s(R.string.profile_screen), 22f, true).apply { gravity = Gravity.CENTER },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        profileHeader.addView(View(this), LinearLayout.LayoutParams(ui.dp(48), 0))
        profileScreen.addView(profileHeader, ui.params(20))
        val login = ui.card(profileScreen)
        profileView = ui.text("", 18f, true)
        loginStateView = ui.text("", 14f).apply { setTextColor(ui.secondary) }
        login.addView(profileView, ui.params(4))
        login.addView(loginStateView, ui.params(12))
        fun fieldLabel(id: Int) = login.addView(ui.text(ui.s(id), 13f).apply { setTextColor(ui.secondary) }, ui.params(5))
        fieldLabel(R.string.portal_address)
        portalUrlField = ui.input("https://portal.example", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI, R.drawable.ic_link)
        portalUrlField.setText(portal)
        portalUrlField.isSaveEnabled = false
        val addressRow = ui.line()
        addressRow.addView(portalUrlField, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        addressRow.addView(ui.button("×") { portalUrlField.text.clear() }.apply { contentDescription = ui.s(R.string.clear_address) },
            LinearLayout.LayoutParams(ui.dp(48), ui.dp(52)).apply { leftMargin = ui.dp(4) })
        login.addView(addressRow, ui.params(10))
        fieldLabel(R.string.portal_username)
        usernameField = ui.input(ui.s(R.string.portal_username), InputType.TYPE_CLASS_TEXT, R.drawable.ic_user)
        usernameField.setText(username); usernameField.isSaveEnabled = false
        login.addView(usernameField, ui.params(10))
        fieldLabel(R.string.portal_password)
        passwordField = ui.input(ui.s(R.string.portal_password), InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD, R.drawable.ic_lock)
        passwordField.transformationMethod = PasswordTransformationMethod.getInstance()
        passwordField.isSaveEnabled = false
        val passwordRow = ui.line()
        passwordRow.addView(passwordField, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        val visibilityButton = ui.iconButton(R.drawable.ic_eye_off, ui.s(R.string.show_password)) {}
        visibilityButton.setOnClickListener {
            val reveal = passwordField.transformationMethod is PasswordTransformationMethod
            val selectionStart = passwordField.selectionStart
            val selectionEnd = passwordField.selectionEnd
            passwordField.transformationMethod = if (reveal) null else PasswordTransformationMethod.getInstance()
            passwordField.setSelection(selectionStart.coerceAtLeast(0), selectionEnd.coerceAtLeast(0))
            visibilityButton.setImageResource(if (reveal) R.drawable.ic_eye else R.drawable.ic_eye_off)
            visibilityButton.contentDescription = ui.s(if (reveal) R.string.hide_password else R.string.show_password)
        }
        passwordRow.addView(visibilityButton,
            LinearLayout.LayoutParams(ui.dp(48), ui.dp(52)).apply { leftMargin = ui.dp(4) })
        login.addView(passwordRow, ui.params(12))
        signInButton = ui.button(ui.s(R.string.sign_in), primary = true, icon = R.drawable.ic_user) { signIn() }
        login.addView(signInButton, ui.params())
        signOutButton = ui.button(ui.s(R.string.sign_out)) { signOut() }
        signOutButton.setTextColor(ui.accent)
        powerButton = ui.iconButton(R.drawable.ic_power, ui.s(R.string.connect)) { toggleConnection() }
        powerGlow = View(this)
        val powerHalo = FrameLayout(this).apply {
            addView(powerGlow, FrameLayout.LayoutParams(ui.dp(160), ui.dp(160), Gravity.CENTER))
            addView(powerButton, FrameLayout.LayoutParams(ui.dp(128), ui.dp(128), Gravity.CENTER))
        }
        homeScreen.addView(powerHalo, LinearLayout.LayoutParams(ui.dp(160), ui.dp(160)).apply {
            gravity = Gravity.CENTER_HORIZONTAL
        })
        stateView = ui.text("", 17f, true).apply {
            gravity = Gravity.CENTER
            accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
        }
        homeScreen.addView(stateView, ui.params(6))
        sessionTimer = Chronometer(this).apply {
            gravity = Gravity.CENTER
            textSize = 16f
            setTextColor(ui.secondary)
            visibility = View.GONE
        }
        homeScreen.addView(sessionTimer, ui.params(6))
        powerAction = ui.text("", 15f).apply {
            gravity = Gravity.CENTER
            importantForAccessibility = View.IMPORTANT_FOR_ACCESSIBILITY_NO
        }
        homeScreen.addView(powerAction, ui.params(20))
        profileButton = ui.button("", icon = R.drawable.ic_profile) { showProfile(true) }.apply {
            gravity = Gravity.START or Gravity.CENTER_VERTICAL
            val chevron = context.getDrawable(R.drawable.ic_profile_chevron)!!.mutate().apply {
                setTint(ui.secondary)
                setBounds(0, 0, ui.dp(18), ui.dp(18))
            }
            setCompoundDrawablesRelative(compoundDrawablesRelative[0], null, chevron, null)
        }
        homeScreen.addView(profileButton, ui.params(12))
        val profileCard = ui.card(homeScreen)
        primaryRoute = ui.button(ui.s(R.string.connection_primary)) { selectConnection("primary") }
        reserveRoute = ui.button(ui.s(R.string.connection_reserve)) { selectConnection("reserve") }
        val routes = ui.line()
        routes.addView(primaryRoute, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply {
            marginEnd = ui.dp(8)
        })
        routes.addView(reserveRoute, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        profileCard.addView(routes, ui.params())
        pingButton = ui.button("—", icon = R.drawable.ic_refresh) { PingMonitor.refresh(this) }
        val pingRow = ui.line()
        pingRow.addView(ui.text(ui.s(R.string.ping)), LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        pingRow.addView(pingButton, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        profileCard.addView(View(this).apply { setBackgroundColor(ui.border) },
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ui.dp(1)).apply {
                bottomMargin = ui.dp(6)
            })
        profileCard.addView(pingRow, ui.params(6))
        profileScreen.addView(ui.text(ui.s(R.string.profile_advanced), 15f, true), ui.params(10))
        val controls = ui.card(profileScreen)
        fun extraAction(button: Button) {
            button.gravity = Gravity.START or Gravity.CENTER_VERTICAL
            controls.addView(button, ui.params(8))
        }
        extraAction(ui.button(ui.s(R.string.import_json), icon = R.drawable.ic_profile) { importProfile() })
        syncButton = ui.button(ui.s(R.string.refresh_connections), icon = R.drawable.ic_refresh) { syncSavedProfile() }
        extraAction(syncButton)
        pilotModeSwitch = if (XhttpPilot.portalSupported()) {
            CheckBox(this).apply {
                text = ui.s(R.string.xhttp_pilot_mode)
                ui.tint(this)
                setOnClickListener {
                    val state = PocState.get(this@MainActivity).first
                    if (canChangePilotMode(state, ClientOperations.busy.get())) {
                        XhttpPilot.setPortalEnabled(this@MainActivity, isChecked)
                    }
                    refresh()
                }
            }.also { controls.addView(it, ui.params()) }
        } else null
        reconnectButton = ui.button(ui.s(R.string.reconnect), icon = R.drawable.ic_refresh) { reconnect() }
        extraAction(reconnectButton)
        extraAction(ui.button(ui.s(R.string.disconnect), danger = true, icon = R.drawable.ic_disconnect) { disconnect() })
        extraAction(signOutButton)
        if (BuildConfig.DEBUG) controls.addView(ui.text(ui.s(R.string.test_version), 12f).apply { setTextColor(ui.secondary) }, ui.params())
        showProfile(showingProfile)
    }

    private fun showProfile(visible: Boolean) {
        if (!visible && showingProfile) {
            passwordField.text.clear()
            passwordField.clearFocus()
            getSystemService(InputMethodManager::class.java)
                .hideSoftInputFromWindow(passwordField.windowToken, 0)
        }
        showingProfile = visible
        homeTitle.visibility = if (visible) View.GONE else View.VISIBLE
        homeScreen.visibility = homeTitle.visibility
        profileScreen.visibility = if (visible) View.VISIBLE else View.GONE
        screenScroll.scrollTo(0, 0)
        refresh()
    }

    private fun toggleConnection() {
        when {
            FamilyVpnService.running -> disconnect()
            !needsProfileUpdate() && hasProfile() -> validateAndConnect()
            else -> showProfile(true)
        }
    }

    @Suppress("DEPRECATION", "OVERRIDE_DEPRECATION")
    override fun onBackPressed() {
        if (showingProfile) showProfile(false) else super.onBackPressed()
    }

    @SuppressLint("UnspecifiedRegisterReceiverFlag")
    override fun onStart() {
        super.onStart()
        val filter = IntentFilter(PocState.ACTION_CHANGED).apply {
            addAction(PingMonitor.ACTION_CHANGED)
            addAction(UpdateRepository.ACTION_CHANGED)
        }
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(stateReceiver, filter, RECEIVER_NOT_EXPORTED)
        else @Suppress("DEPRECATION") registerReceiver(stateReceiver, filter)
        wasRunning = FamilyVpnService.running
        screenStarted = true
        refresh()
    }
    override fun onResume() {
        super.onResume()
        if (appearance != AppPreferences.language(this) + AppPreferences.theme(this) + UiKit(this).dark) render()
        refresh()
        updatePromptResumed = true
        requestNotificationPermissionOnFirstOpen()
        UpdateScheduler.onOpen(this)
        showUpdatePrompt()
    }

    override fun onPause() {
        updatePromptResumed = false
        super.onPause()
    }

    override fun onDestroy() {
        updateDialog?.dismiss()
        super.onDestroy()
    }

    private var notificationPermissionPending = false

    private fun requestNotificationPermissionOnFirstOpen() {
        if (Build.VERSION.SDK_INT < 33 ||
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        val prefs = getSharedPreferences("update_state", Context.MODE_PRIVATE)
        if (prefs.getBoolean("update_notification_permission_requested", false)) return
        prefs.edit().putBoolean("update_notification_permission_requested", true).apply()
        notificationPermissionPending = true
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), updatePermissionRequest)
    }

    private fun showUpdatePrompt() {
        if (BuildConfig.DEBUG || !updatePromptResumed || isFinishing || updateDialog != null ||
            notificationPermissionPending || UpdateRepository.busy.get() ||
            UpdateInstaller.state in setOf("DOWNLOADING", "READY", "PERMISSION", "CONFIRM", "INSTALLING")) return
        val update = UpdateRepository.cached(this) ?: return
        val prefs = getSharedPreferences("update_state", Context.MODE_PRIVATE)
        val today = UpdateScheduler.today()
        if (prefs.getString("attempt_day", null) != today) return
        val code = update.metadata.versionCode
        if (prefs.getString("prompt_day", null) == today && prefs.getInt("prompt_code", 0) == code) return
        fun markHandled() {
            prefs.edit().putString("prompt_day", UpdateScheduler.today()).putInt("prompt_code", code).apply()
        }
        val theme = if (ui.dark) android.R.style.Theme_Material_Dialog_Alert else android.R.style.Theme_Material_Light_Dialog_Alert
        updateDialog = AlertDialog.Builder(this, theme)
            .setTitle(ui.s(R.string.update_available, update.metadata.versionName))
            .setMessage(update.notes.ifBlank { ui.s(R.string.update_no_notes) })
            .setPositiveButton(ui.s(R.string.update_install)) { _, _ ->
                markHandled()
                startActivity(Intent(this, SettingsActivity::class.java)
                    .putExtra("open_update", true).putExtra("install_update_code", code))
            }
            .setNegativeButton(ui.s(R.string.update_later)) { _, _ -> markHandled() }
            .setCancelable(false)
            .create().apply {
                setOnDismissListener { updateDialog = null }
                show()
            }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == updatePermissionRequest) {
            notificationPermissionPending = false
            UpdateRepository.cached(this)?.let { UpdateNotifications.notify(this, it.metadata) }
            showUpdatePrompt()
        }
    }

    override fun onStop() {
        screenStarted = false
        powerPulse?.cancel()
        powerPulse = null
        sessionTimer.stop()
        unregisterReceiver(stateReceiver)
        super.onStop()
    }
    override fun onConfigurationChanged(newConfig: Configuration) { super.onConfigurationChanged(newConfig); render() }
    override fun onSaveInstanceState(outState: Bundle) {
        outState.putString("portal", portalUrlField.text.toString()); outState.putString("username", usernameField.text.toString())
        outState.putBoolean("showingProfile", showingProfile)
        super.onSaveInstanceState(outState)
    }

    @Deprecated("Android VPN permission and document picker activity results")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == vpnRequest && resultCode == RESULT_OK) connect()
        if (requestCode == vpnRequest && resultCode != RESULT_OK) PocState.set(this, "DISCONNECTED")
        if (requestCode != importRequest || resultCode != RESULT_OK) return
        val uri = data?.data ?: return
        operation(R.string.validating) {
            val text = contentResolver.openInputStream(uri).use { input ->
                requireNotNull(input)
                val output = java.io.ByteArrayOutputStream()
                val buffer = ByteArray(8192)
                while (true) { val count = input.read(buffer); if (count < 0) break; require(output.size() + count <= 1_048_576); output.write(buffer, 0, count) }
                output.toString("UTF-8")
            }
            SingBoxRuntime.ensureSetup(this)
            Libbox.checkConfig(RuntimeConfig.prepare(this, ReferenceConfig.prepare(text)))
            profileFile().writeText(text)
            R.string.local_profile
        }
    }

    private fun importProfile() {
        if (ClientOperations.busy.get()) return
        if (FamilyVpnService.running) { toast(R.string.import_running); return }
        startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE); type = "application/json"
            putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("application/json", "text/plain", "*/*"))
        }, importRequest)
    }
    private fun validateAndConnect() {
        if (ClientOperations.busy.get() || FamilyVpnService.running) return
        if (!hasProfile()) { toast(R.string.no_profile); return }
        val permission = VpnService.prepare(this)
        if (permission != null) startActivityForResult(permission, vpnRequest) else connect()
    }
    private fun reconnect() {
        if (ClientOperations.busy.get() || !FamilyVpnService.running) return
        PocState.set(this, "CONNECTING")
        startService(Intent(this, FamilyVpnService::class.java).setAction(FamilyVpnService.ACTION_RECONNECT))
    }
    private fun selectConnection(role: String) {
        if (!canChangePilotMode(PocState.get(this).first, ClientOperations.busy.get())) return
        val saved = runCatching { SecureClientStore.load(this) }.getOrNull() ?: return
        runCatching {
            SecureClientStore.update(this) { current ->
                check(ManagedProfiles.owner(current) == ManagedProfiles.owner(saved))
                ManagedProfiles.select(current, role)
            }
            if (XhttpPilot.portalEnabled(this)) XhttpPilot.setPortalEnabled(this, false)
        }.onFailure { toast(R.string.connection_unavailable) }
        refresh()
    }

    private fun needsProfileUpdate(): Boolean {
        if (XhttpPilot.available(this)) return XhttpPilot.profileExpired(this)
        val saved = runCatching { SecureClientStore.load(this) }.getOrNull() ?: return false
        return runCatching { ManagedProfiles.profile(saved) }.exceptionOrNull() is ConnectionDisabled
    }

    private fun connect() {
        PocState.set(this, "CONNECTING")
        val intent = Intent(this, FamilyVpnService::class.java).setAction(FamilyVpnService.ACTION_CONNECT)
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(intent) else startService(intent)
    }
    private fun disconnect() { startService(Intent(this, FamilyVpnService::class.java).setAction(FamilyVpnService.ACTION_DISCONNECT)) }
    private fun profileFile() = File(filesDir, "reference-profile.json")
    private fun hasProfile(): Boolean {
        if (XhttpPilot.portalEnabled(this)) return XhttpPilot.available(this)
        return XhttpPilot.available(this) ||
            runCatching { SecureClientStore.load(this) != null }.getOrDefault(false) || profileFile().isFile
    }

    private fun operation(message: Int, successNotice: Int? = null, action: () -> Int) {
        if (!ClientOperations.busy.compareAndSet(false, true)) return
        ClientOperations.message = message; ClientOperations.error = null; refresh()
        Thread {
            val result = runCatching { synchronized(ClientSessionCoordinator.lock) { action() } }
            ClientOperations.message = result.getOrDefault(R.string.operation_failed)
            ClientOperations.error = result.exceptionOrNull()
            ClientOperations.busy.set(false)
            sendBroadcast(Intent(PocState.ACTION_CHANGED).setPackage(packageName))
            if (result.isSuccess && successNotice != null) runOnUiThread {
                android.widget.Toast.makeText(applicationContext,
                    AppPreferences.localized(applicationContext).getString(successNotice),
                    android.widget.Toast.LENGTH_LONG).show()
            }
        }.start()
    }
    private fun signIn() {
        val address = portalUrlField.text.toString().trim()
        val username = usernameField.text.toString().trim()
        val password = passwordField.text.toString(); passwordField.text.clear()
        operation(R.string.signing_in) {
            val api = ClientApi(address)
            val pilotMode = XhttpPilot.portalEnabled(this)
            if (pilotMode) {
                check(!FamilyVpnService.running)
                XhttpPilot.clearPortalProfile(this)
            }
            val previous = SecureClientStore.load(this)
            val tokens = api.login(username, password)
            val access = tokens.getString("access_token")
            val pilotProfile = if (pilotMode) try {
                api.xhttpPilot(access).also { XhttpProfile.parse(it) }
            } catch (error: Exception) {
                runCatching { api.logout(access) }
                throw error
            } else null
            val candidate = try {
                val response = validateProfiles(api.profiles(access))
                ManagedProfiles.merge(previous, response, api.baseUrl,
                    tokens.getString("refresh_token"), username).copy(pendingRequestId = null, authRequired = false)
            } catch (error: Exception) {
                ManagedProfiles.restoreSession(previous, api.baseUrl, username,
                    tokens.getString("refresh_token"), error)
                    ?: run { runCatching { api.logout(access) }; throw error }
            }
            SecureClientStore.save(this, candidate)
            ClientSessionCoordinator.requireLogin(this, false)
            ClientSessionCoordinator.forgetAccess()
            if (pilotProfile != null) {
                XhttpPilot.savePortalProfile(this, pilotProfile, renewable = true)
                getPreferences(MODE_PRIVATE).edit().putString("last_verified_portal", api.baseUrl).apply()
                PocState.set(this, "DISCONNECTED")
                return@operation R.string.profile_ready
            }
            getPreferences(MODE_PRIVATE).edit().putString("last_verified_portal", api.baseUrl).apply()
            stopRevokedRuntime(candidate)
            DiagnosticUploader.accountReady(this)
            if (candidate.accessDenied) R.string.connection_disabled
                else if (previous != null && ManagedProfiles.owner(candidate) == ManagedProfiles.owner(previous)) R.string.session_restored
                else R.string.profile_ready
        }
    }
    private fun validateProfiles(response: ProfileSetResponse): ProfileSetResponse {
        val copy = org.json.JSONObject(response.value.toString())
        val entries = copy.getJSONArray("connections")
        SingBoxRuntime.ensureSetup(this)
        for (index in 0 until entries.length()) {
            val entry = entries.getJSONObject(index)
            if (entry.getString("status") != "available") continue
            val source = ClientProfile.buildConfig(entry.getJSONObject("profile"))
            try { Libbox.checkConfig(RuntimeConfig.prepare(this, source)) }
            catch (_: Exception) { entry.put("status", "unavailable").put("profile", org.json.JSONObject.NULL) }
        }
        return ProfileSetResponse(copy, response.legacy)
    }
    private fun stopRevokedRuntime(saved: SavedClient) {
        val active = FamilyVpnService.activeConnection ?: return
        if (active.owner != ManagedProfiles.owner(saved)) return
        val entry = ManagedProfiles.entries(saved).firstOrNull { it.getString("connection_id") == active.connectionId }
        if (saved.accessDenied || entry?.getString("status") == "disabled") disconnect()
    }
    private fun syncSavedProfile() {
        if (!runCatching { SecureClientStore.load(this) != null }.getOrDefault(false)) return
        operation(R.string.syncing) {
            val saved = SecureClientStore.load(this) ?: return@operation R.string.no_profile
            if (ClientSessionCoordinator.requiresLogin(this)) return@operation R.string.sign_in_again
            try {
                val api = ClientApi(saved.portalUrl)
                if (XhttpPilot.portalEnabled(this)) {
                    if (FamilyVpnService.running) return@operation R.string.saved_profile
                    val id = XhttpPilot.renewableProfileId(this) ?: return@operation R.string.sign_in_again
                    val profile = ClientSessionCoordinator.authorized(this, api) { api.xhttpPilot(it) }
                    if (profile.optString("profile_id") != id) return@operation R.string.sign_in_again
                    XhttpPilot.savePortalProfile(this, profile, renewable = true)
                    PocState.set(this, "DISCONNECTED")
                    return@operation R.string.profile_updated
                }
                val response = ClientSessionCoordinator.authorized(this, api) { api.profiles(it) }
                val validated = validateProfiles(response)
                val candidate = SecureClientStore.update(this) { current ->
                    check(ManagedProfiles.owner(current) == ManagedProfiles.owner(saved))
                    ManagedProfiles.merge(current, validated, current.portalUrl, current.refreshToken, current.username)
                }
                stopRevokedRuntime(candidate)
                DiagnosticUploader.accountReady(this)
                R.string.profile_updated
            } catch (error: ClientApiException) {
                if (error.code == "VPN_ACCESS_DENIED") {
                    if (XhttpPilot.portalEnabled(this)) {
                        XhttpPilot.clearPortalProfile(this)
                        return@operation R.string.connection_disabled
                    }
                    val denied = SecureClientStore.update(this) { it.copy(accessDenied = true) }
                    stopRevokedRuntime(denied); R.string.connection_disabled
                } else if (error.code == "AUTH_REQUIRED") {
                    ClientSessionCoordinator.requireLogin(this, true); R.string.sign_in_again
                } else R.string.saved_profile
            } catch (_: Exception) { R.string.saved_profile }
        }
    }
    private fun signOut() = operation(R.string.signing_out) {
        if (XhttpPilot.portalEnabled(this)) {
            XhttpPilot.clearPortalProfile(this)
            disconnect()
        }
        val saved = SecureClientStore.load(this)
        if (saved != null && !ClientSessionCoordinator.requiresLogin(this)) {
            val api = ClientApi(saved.portalUrl)
            try {
                ClientSessionCoordinator.authorized(this, api) { api.logout(it) }
            } catch (error: ClientApiException) { if (error.status != 401) throw error }
            SecureClientStore.clear(this)
        }
        if (ClientSessionCoordinator.requiresLogin(this)) SecureClientStore.clear(this)
        ClientSessionCoordinator.requireLogin(this, false)
        ClientSessionCoordinator.forgetAccess()
        disconnect(); R.string.signed_out
    }
    private fun safeError(error: Throwable?): String = ui.s(when (error) {
        is DomainBypassUnsupported -> R.string.domain_unsupported
        is BypassConflict -> R.string.bypass_conflict
        is ClientApiException -> when (error.code) {
            "INVALID_CREDENTIALS" -> R.string.credentials_error
            "AUTH_REQUIRED", "VPN_ACCESS_DENIED" -> R.string.sign_in_again
            "RATE_LIMITED" -> R.string.rate_limit
            "BACKEND_UPDATE_REQUIRED" -> R.string.backend_update_required
            else -> R.string.network_error
        }
        is IllegalArgumentException -> R.string.url_error
        else -> R.string.network_error
    })
    private fun canChangePilotMode(state: String, busy: Boolean): Boolean =
        !busy && !FamilyVpnService.running && state !in setOf("CONNECTING", "VALIDATING", "STOPPING")

    private fun refresh() {
        if (!::ui.isInitialized) return
        val saved = runCatching { SecureClientStore.load(this) }.getOrNull()
        profileView.text = if (XhttpPilot.available(this)) {
            if (BuildConfig.DEBUG) "XHTTP pilot · debug" else "XHTTP"
        }
            else if (saved != null) ui.s(R.string.my_profile, saved.profile.optString("display_name"))
            else if (profileFile().isFile) ui.s(R.string.local_profile) else ui.s(R.string.no_profile)
        profileButton.text = ui.s(R.string.profile_screen) + "\n" +
            (if (XhttpPilot.available(this)) "XHTTP" else saved?.profile?.optString("display_name")
                ?.takeIf { it.isNotBlank() } ?: profileView.text)
        loginStateView.text = if (ClientOperations.message == R.string.operation_failed) ui.s(R.string.operation_failed, safeError(ClientOperations.error))
            else if (saved == null && !ClientOperations.busy.get() && ClientOperations.message == R.string.profile_ready) "" else ui.s(ClientOperations.message)
        loginStateView.visibility = if (loginStateView.text.isBlank()) View.GONE else View.VISIBLE
        val (state, error) = PocState.get(this)
        stateView.text = if (FamilyVpnService.running) ui.s(if (PingMonitor.state == "READY") R.string.connected else R.string.core_running)
            else ui.s(when (state) { "CONNECTING" -> R.string.connecting; "VALIDATING" -> R.string.validating; "STOPPING" -> R.string.stopping; "FAILED" -> R.string.vpn_failed; else -> R.string.disconnected })
        if (error == "BYPASS_CONFLICT") stateView.text = ui.s(R.string.bypass_conflict)
        if (error == "CONNECTION_DISABLED") stateView.text = ui.s(R.string.connection_disabled)
        if (error == "CONNECTION_UNAVAILABLE" || error == "CONFIG_REJECTED") stateView.text = ui.s(R.string.connection_unavailable)
        if (error == "PILOT_ACCESS_FAILED") stateView.text = ui.s(R.string.pilot_access_failed)
        val pilotExpired = !FamilyVpnService.running && XhttpPilot.available(this) && XhttpPilot.profileExpired(this)
        if (error == "PILOT_EXPIRED" || pilotExpired) {
            stateView.text = ui.s(R.string.profile_expired_short)
        }
        if (error == "PILOT_CORE_EXITED") stateView.text = ui.s(R.string.pilot_core_exited)
        if (error == "PILOT_NETWORK_CHANGED") stateView.text = ui.s(R.string.pilot_network_changed)
        stateView.setTextColor(if (FamilyVpnService.running && PingMonitor.state == "READY") ui.success else if (state == "FAILED") ui.error else ui.secondary)
        pingButton.text = when (PingMonitor.state) { "READY" -> ui.s(R.string.ping_ms, PingMonitor.milliseconds ?: 0L); "BUSY" -> ui.s(R.string.ping_busy); "UNAVAILABLE" -> ui.s(R.string.ping_unavailable); else -> "—" }
        pingButton.isEnabled = FamilyVpnService.running && PingMonitor.state != "BUSY"
        val busy = ClientOperations.busy.get()
        pilotModeSwitch?.apply {
            isChecked = XhttpPilot.portalEnabled(this@MainActivity)
            isEnabled = canChangePilotMode(state, busy)
        }
        val running = FamilyVpnService.running
        val sessionStart = FamilyVpnService.sessionStartedAt
        val showTimer = running && sessionStart > 0 && screenStarted && !showingProfile
        sessionTimer.visibility = if (showTimer) View.VISIBLE else View.GONE
        if (showTimer) {
            if (sessionTimer.base != sessionStart) sessionTimer.base = sessionStart
            sessionTimer.start()
        } else {
            sessionTimer.stop()
        }
        val pilot = XhttpPilot.portalEnabled(this)
        val activeRole = FamilyVpnService.activeConnection?.connectionId
        val selected = activeRole ?: if (XhttpPilot.available(this) || pilot) "xhttp-pilot"
            else saved?.selectedConnectionId
        val routes = saved?.let(ManagedProfiles::entries).orEmpty()
        val canSelect = canChangePilotMode(state, busy)
        for ((role, button) in listOf("primary" to primaryRoute, "reserve" to reserveRoute)) {
            val selectedRoute = role == selected || role == "primary" && selected == "xhttp-pilot"
            button.isSelected = selectedRoute
            button.isEnabled = canSelect && (pilot || !XhttpPilot.available(this)) && routes.any {
                it.optString("connection_id") == role && it.optString("status") != "disabled"
            } && !(role == "primary" && selected == "xhttp-pilot")
            button.background = ui.shape(stroke = if (selectedRoute) ui.accent else ui.border)
            button.setTextColor(if (selectedRoute) ui.accent else if (button.isEnabled) ui.foreground else ui.secondary)
        }
        reconnectButton.isEnabled = !busy && FamilyVpnService.running && state !in setOf("CONNECTING", "STOPPING")
        reconnectButton.visibility = if (running) View.VISIBLE else View.GONE
        syncButton.visibility = if (saved == null) android.view.View.GONE else android.view.View.VISIBLE
        syncButton.isEnabled = !busy
        signInButton.isEnabled = !busy; signOutButton.isEnabled = !busy
        signInButton.text = ui.s(if (saved != null && ClientSessionCoordinator.requiresLogin(this)) R.string.restore_session else R.string.profile_submit)
        val actionable = state != "STOPPING" &&
            (running || !busy && state !in setOf("VALIDATING", "CONNECTING"))
        val connecting = state == "CONNECTING" || state == "VALIDATING"
        val action = ui.s(when {
            running -> R.string.disconnect
            actionable && (needsProfileUpdate() || !hasProfile()) -> R.string.update_profile
            else -> R.string.connect
        })
        powerButton.contentDescription = if (actionable) action else stateView.text
        powerButton.isEnabled = actionable
        powerAction.text = if (actionable) action else ""
        powerAction.visibility = if (actionable) View.VISIBLE else View.INVISIBLE
        val color = when {
            running -> ui.success
            connecting -> ui.accent
            else -> ui.secondary
        }
        powerButton.setColorFilter(color)
        powerButton.background = GradientDrawable(GradientDrawable.Orientation.TL_BR,
            intArrayOf(ui.surface, if (running || connecting) color and 0x33ffffff else ui.surface)).apply {
            shape = GradientDrawable.OVAL
            setStroke(ui.dp(3), color)
        }
        powerGlow.background = GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,
            intArrayOf(color and 0x88ffffff.toInt(), color and 0x00ffffff)).apply {
            shape = GradientDrawable.OVAL
            gradientType = GradientDrawable.RADIAL_GRADIENT
            gradientRadius = ui.dp(80).toFloat()
        }
        if (connecting && screenStarted && !showingProfile) {
            if (powerPulse == null) {
                powerPulse = ObjectAnimator.ofFloat(powerGlow, View.ALPHA, 0.35f, 1f).apply {
                    duration = 850
                    repeatMode = ValueAnimator.REVERSE
                    repeatCount = ValueAnimator.INFINITE
                    start()
                }
            }
        } else {
            powerPulse?.cancel()
            powerPulse = null
            powerGlow.alpha = if (running) 1f else 0f
        }
        if (screenStarted && running && !wasRunning && !showingProfile) {
            powerButton.performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK)
        }
        wasRunning = running
    }
    private fun toast(id: Int) = android.widget.Toast.makeText(this, ui.s(id), android.widget.Toast.LENGTH_LONG).show()
}
