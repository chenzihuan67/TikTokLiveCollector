# Browser-friendly modern Windows Explorer picker. Receives a preferred initial
# directory, returns selected full path as UTF-8 stdout, or empty on Cancel.
# It is launched only on a direct local UI button press. No global setup.
param([string]$Initial = '')
$ErrorActionPreference = 'Stop'
try {
  Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

[ComImport, Guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")]
internal class FileOpenDialogRCW { }

[ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")]
internal interface IShellItem {
    void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
    void GetParent(out IShellItem ppsi);
    void GetDisplayName(uint sigdnName, out IntPtr ppszName);
    void GetAttributes(uint sfgaoMask, out uint psfgaoAttribs);
    void Compare(IShellItem psi, uint hint, out int piOrder);
}
[ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("42F85136-DB7E-439C-85F1-E4075D135FC8")]
internal interface IFileDialog {
    [PreserveSig] int Show(IntPtr parent);
    void SetFileTypes(uint n, IntPtr types);
    void SetFileTypeIndex(uint index);
    void GetFileTypeIndex(out uint index);
    void Advise(IntPtr events, out uint cookie);
    void Unadvise(uint cookie);
    void SetOptions(uint options);
    void GetOptions(out uint options);
    void SetDefaultFolder(IShellItem folder);
    void SetFolder(IShellItem folder);
    void GetFolder(out IShellItem folder);
    void GetCurrentSelection(out IShellItem selected);
    void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string name);
    void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string name);
    void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string title);
    void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
    void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string label);
    void GetResult(out IShellItem selected);
}
public static class ExplorerFolderPicker {
    [DllImport("shell32.dll", CharSet=CharSet.Unicode, PreserveSig=false)]
    private static extern void SHCreateItemFromParsingName(
        [MarshalAs(UnmanagedType.LPWStr)] string path, IntPtr bind,
        [In] ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out IShellItem result);
    public static string Pick(string initial) {
        IFileDialog dialog = (IFileDialog)(new FileOpenDialogRCW());
        try {
            uint options; dialog.GetOptions(out options);
            dialog.SetOptions(options | 0x20u | 0x40u);  // FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM
            dialog.SetTitle("TikTok LIVE Collector - Select folder");
            if (!String.IsNullOrEmpty(initial) && System.IO.Directory.Exists(initial)) {
                IShellItem item = null;
                Guid iid = new Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE");
                try { SHCreateItemFromParsingName(initial, IntPtr.Zero, ref iid, out item); dialog.SetFolder(item); }
                catch (COMException) { }
                finally { if(item != null) Marshal.ReleaseComObject(item); }
            }
            int hr = dialog.Show(IntPtr.Zero);
            if (hr == unchecked((int)0x800704C7)) return ""; // user cancelled
            Marshal.ThrowExceptionForHR(hr);
            IShellItem selected; dialog.GetResult(out selected);
            try {
                IntPtr ptr; selected.GetDisplayName(0x80058000u, out ptr); // SIGDN_FILESYSPATH
                try { return Marshal.PtrToStringUni(ptr) ?? ""; }
                finally { Marshal.FreeCoTaskMem(ptr); }
            } finally { Marshal.ReleaseComObject(selected); }
        } finally { Marshal.ReleaseComObject(dialog); }
    }
}
'@ -ErrorAction Stop
  $selected = [ExplorerFolderPicker]::Pick($Initial)
  if ($selected) {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    [Console]::Write($selected)
  }
  exit 0
} catch {
  # Fallback for machines where Windows COM or C# type compilation is blocked.
  try {
    Add-Type -AssemblyName System.Windows.Forms
    $f = New-Object System.Windows.Forms.FolderBrowserDialog
    $f.AutoUpgradeEnabled = $true
    $f.Description = 'TikTok LIVE Collector: choose folder'
    if ($Initial -and [IO.Directory]::Exists($Initial)) { $f.SelectedPath = $Initial }
    if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
      [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
      [Console]::Write($f.SelectedPath)
    }
    exit 0
  } catch { [Console]::Error.Write($_.Exception.Message); exit 1 }
}
