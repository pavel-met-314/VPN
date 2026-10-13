plugins { id("com.android.application") version "8.13.2" }
android {
    namespace = "com.familyvpn.qa"
    compileSdk = 36
    defaultConfig { applicationId = "com.familyvpn.qa"; minSdk = 24; targetSdk = 35; versionCode = 1; versionName = "1" }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
}