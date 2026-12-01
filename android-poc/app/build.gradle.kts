plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val pilotRelease = providers.gradleProperty("pilotXrayReleaseDir").orNull

android {
    namespace = "com.familyvpn.poc"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.familyvpn.android"
        minSdk = 24
        targetSdk = 35
        versionCode = if (pilotRelease == null) 10 else 16
        versionName = if (pilotRelease == null) "0.1.0.9" else "0.1.0.15"
        buildConfigField("boolean", "XHTTP_PORTAL_PILOT", "false")
        testInstrumentationRunner = "com.familyvpn.poc.ClientSmokeInstrumentation"
    }

    buildTypes {
        getByName("debug") {
            applicationIdSuffix = ".debug"
            buildConfigField("boolean", "XHTTP_PORTAL_PILOT", "true")
        }
        getByName("release") {
            buildConfigField("boolean", "XHTTP_PORTAL_PILOT", (pilotRelease != null).toString())
        }
    }

    buildFeatures { buildConfig = true }
    providers.gradleProperty("pilotXrayJni").orNull?.let { path ->
        sourceSets.getByName("debug").jniLibs.srcDir(path)
    }
    pilotRelease?.let { path ->
        val root = file(path)
        check(root.resolve("jni/arm64-v8a/libfamilyxray.so").isFile)
        check(root.resolve("assets/licenses/Xray-core-LICENSE").isFile)
        check(root.resolve("assets/licenses/Xray-core-NOTICE.txt").isFile)
        sourceSets.getByName("release").apply {
            jniLibs.srcDir(root.resolve("jni"))
            assets.srcDir(root.resolve("assets"))
        }
    }
    bundle { language { enableSplit = false } }

    testOptions { unitTests.isReturnDefaultValues = true }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    packaging {
        jniLibs.useLegacyPackaging = true
    }
}

dependencies {
    releaseImplementation(files("libs/libbox.aar"))
    // Optional native emulator build; the signed release always uses the pinned ARM64 artifact.
    debugImplementation(files(providers.gradleProperty("qaLibbox").getOrElse("libs/libbox.aar")))
    testImplementation("junit:junit:4.13.2")
}
