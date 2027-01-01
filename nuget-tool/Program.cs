using System.Diagnostics;

var baseDir = AppContext.BaseDirectory;
var exePath = Path.Combine(baseDir, "AeroDrop.exe");

if (!File.Exists(exePath))
{
    Console.Error.WriteLine($"AeroDrop binary not found at: {exePath}");
    return 1;
}

var psi = new ProcessStartInfo
{
    FileName = exePath,
    UseShellExecute = false,
};

foreach (var arg in args)
{
    psi.ArgumentList.Add(arg);
}

using var proc = Process.Start(psi);
if (proc is null)
{
    Console.Error.WriteLine("Failed to start AeroDrop.exe");
    return 1;
}

proc.WaitForExit();
return proc.ExitCode;
