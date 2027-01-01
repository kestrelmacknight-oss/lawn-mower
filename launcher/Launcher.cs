// Lawn Mower launcher (c) 2026 GryphonHeart LLC. All rights reserved.
// Starts lawnmower.py from this folder with no console window. What it opens depends on
// the exe's name, so older Stream Deck buttons keep working:
//   Lawn Mower.exe     opens the window
//   Auto Clipper.exe   starts Lawn Mower in the tray (for the go-live button)
//   Review Clips.exe   opens the window on the Clips tab
// Uses the Python bundled by the installer (python\pythonw.exe) when there is one, otherwise
// pythonw.exe from PATH. Build with build-launchers.ps1.
using System;
using System.Diagnostics;
using System.IO;

static class Launcher {
    [STAThread]
    static int Main() {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string name = Path.GetFileNameWithoutExtension(Process.GetCurrentProcess().MainModule.FileName).ToLowerInvariant();
        string args = name == "auto clipper" ? " --tray" : name == "review clips" ? " --clips" : "";
        string bundled = Path.Combine(dir, "python", "pythonw.exe");
        string python = File.Exists(bundled) ? bundled : "pythonw.exe";
        var psi = new ProcessStartInfo(python, "\"" + Path.Combine(dir, "lawnmower.py") + "\"" + args);
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.WorkingDirectory = dir;
        Process.Start(psi);
        return 0;
    }
}
