// Lawn Mower launcher (c) 2026 GryphonHeart LLC. All rights reserved.
// Starts lawnmower.py from this folder with no console window. What it opens depends on
// the exe's name, so older Stream Deck buttons keep working:
//   Lawn Mower.exe     opens the window
//   Auto Clipper.exe   starts Lawn Mower in the tray (for the go-live button)
//   Review Clips.exe   opens the window on the Clips tab
// Build with build-launchers.ps1.
using System;
using System.Diagnostics;
using System.IO;

static class Launcher {
    [STAThread]
    static int Main() {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string name = Path.GetFileNameWithoutExtension(Process.GetCurrentProcess().MainModule.FileName).ToLowerInvariant();
        string args = name == "auto clipper" ? " --tray" : name == "review clips" ? " --clips" : "";
        var psi = new ProcessStartInfo("pythonw.exe", "\"" + Path.Combine(dir, "lawnmower.py") + "\"" + args);
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.WorkingDirectory = dir;
        Process.Start(psi);
        return 0;
    }
}
