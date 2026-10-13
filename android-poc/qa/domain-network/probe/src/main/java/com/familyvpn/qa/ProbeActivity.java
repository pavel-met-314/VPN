package com.familyvpn.qa;
import android.app.Activity;
import android.os.Bundle;
import android.content.Intent;
import java.net.*;
import java.nio.charset.StandardCharsets;
public class ProbeActivity extends Activity {
 @Override public void onCreate(Bundle saved) {
  super.onCreate(saved);
  new Thread(() -> {
   String route = "ERROR";
   try (Socket socket = new Socket()) {
    socket.connect(new InetSocketAddress("10.0.2.2",38080),3000); socket.setSoTimeout(5000);
    socket.getOutputStream().write("GET / HTTP/1.1\r\nHost: control.test\r\nConnection: close\r\n\r\n".getBytes(StandardCharsets.UTF_8));
    java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream(); byte[] buffer = new byte[1024]; int count;
    while((count=socket.getInputStream().read(buffer))!=-1) out.write(buffer,0,count);
    route = new String(out.toByteArray(),StandardCharsets.UTF_8).split("\r\n\r\n",2)[1].trim();
   } catch(Exception ignored) {}
   sendBroadcast(new Intent("com.familyvpn.qa.RESULT").setPackage("com.familyvpn.android.debug").putExtra("route",route));
   runOnUiThread(() -> finish());
  }).start();
 }
}