using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Windows.Forms;
using System.Drawing;

// Single operator entry. Build on Windows using .NET Framework compiler.
// No installation, registry changes, PATH edits, or global package management.
internal sealed class Launcher : Form {
    readonly string root=AppDomain.CurrentDomain.BaseDirectory;
    readonly Label status=new Label();
    readonly Button open=new Button();
    readonly Button stop=new Button();
    readonly ProgressBar progress=new ProgressBar();
    Process server;
    string url;
    bool stopping;
    public Launcher() {
        Text="TikTok LIVE Collector";
        Font=new Font("Segoe UI",11);
        Size=new Size(620,300);
        MinimumSize=new Size(620,300);
        StartPosition=FormStartPosition.CenterScreen;
        var title=new Label{Text="TTLS",Font=new Font("Segoe UI",25,FontStyle.Bold),AutoSize=true,Location=new Point(26,22)};
        status.SetBounds(28,82,548,75);status.Text="正在检查本地运行环境…";
        progress.SetBounds(28,156,548,12);progress.Style=ProgressBarStyle.Marquee;progress.MarqueeAnimationSpeed=30;
        open.Text="打开工作台";open.SetBounds(28,190,160,40);open.Enabled=false;open.Click+=(s,e)=>OpenPanel();
        stop.Text="安全退出";stop.SetBounds(410,190,166,40);stop.Click+=(s,e)=>Close();
        Controls.AddRange(new Control[]{title,status,progress,open,stop});
        Shown+=(s,e)=>StartCollector();
        FormClosing+=(s,e)=>StopCollector(e);
    }
    void Post(Action action) { if(!IsDisposed && IsHandleCreated) BeginInvoke(action); }
    void StartCollector() {
        try {
            string exe=Path.Combine(root,"runtime","python.exe");
            if(!File.Exists(exe))throw new IOException("本地运行环境不完整，未启动。");
            string state=Path.Combine(root,"_runtime_state");Directory.CreateDirectory(state);
            string log=Path.Combine(state,"launcher.log");
            var info=new ProcessStartInfo(exe,"-I -s -m ttls.app --launcher --no-browser --home \""+root.TrimEnd('\\')+"\"") {
                WorkingDirectory=root,UseShellExecute=false,CreateNoWindow=true,
                RedirectStandardInput=true,RedirectStandardOutput=true,RedirectStandardError=true,
                StandardOutputEncoding=Encoding.UTF8,StandardErrorEncoding=Encoding.UTF8
            };
            info.EnvironmentVariables["TEMP"]=state; info.EnvironmentVariables["TMP"]=state;
            info.EnvironmentVariables["APPDATA"]=state;info.EnvironmentVariables["LOCALAPPDATA"]=state;
            info.EnvironmentVariables["PYTHONNOUSERSITE"]="1";info.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"]="1";
            server=new Process{StartInfo=info,EnableRaisingEvents=true};
            server.OutputDataReceived+=(s,e)=>{
                if(e.Data==null)return;
                Uri endpoint;
                if(Uri.TryCreate(e.Data,UriKind.Absolute,out endpoint)&&endpoint.Scheme=="http"&&endpoint.Host=="127.0.0.1") {
                    url=endpoint.AbsoluteUri;
                    Post(()=>{status.Text="工作台已启动。历史接续在后台进行，不阻止新采集。";progress.Style=ProgressBarStyle.Blocks;progress.Value=100;open.Enabled=true;OpenPanel();});
                }
            };
            server.ErrorDataReceived+=(s,e)=>{if(e.Data!=null)try{File.AppendAllText(log,e.Data+Environment.NewLine,Encoding.UTF8);}catch(IOException){}};
            server.Exited+=(s,e)=>Post(()=>{if(!stopping){status.Text="程序已停止，请查看本地启动日志。";open.Enabled=false;progress.Style=ProgressBarStyle.Blocks;}});
            if(!server.Start())throw new IOException("启动失败");
            server.BeginOutputReadLine();server.BeginErrorReadLine();
        } catch(Exception e) {status.Text=e.Message;progress.Style=ProgressBarStyle.Blocks;}
    }
    void OpenPanel() {
        if(String.IsNullOrEmpty(url))return;
        try {
            string edge=null;
            foreach(var basePath in new[]{Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles)}) {
                string path=Path.Combine(basePath,"Microsoft","Edge","Application","msedge.exe");
                if(File.Exists(path)){edge=path;break;}
            }
            if(edge==null){status.Text="工作台运行中："+url+"（未找到系统 Edge，请在浏览器打开）";Clipboard.SetText(url);return;}
            string profile=Path.Combine(root,"_runtime_state","browser");
            Process.Start(new ProcessStartInfo(edge,"--app="+url+" --user-data-dir=\""+profile+"\" --no-first-run --disable-sync"){UseShellExecute=false});
        } catch(Exception e) {status.Text=e.Message;}
    }
    void StopCollector(FormClosingEventArgs e) {
        if(server==null || server.HasExited)return;
        e.Cancel=true;
        if(stopping)return;stopping=true;stop.Enabled=false;open.Enabled=false;
        status.Text="正在停止采集、持久化事件并关闭后台工作…";progress.Style=ProgressBarStyle.Marquee;
        System.Threading.Tasks.Task.Run(()=>{
            try {server.StandardInput.WriteLine("stop");server.StandardInput.Flush();server.StandardInput.Close();}
            catch(IOException){}
            if(server.WaitForExit(30000)){Post(()=>Close());}
            else Post(()=>{stopping=false;stop.Enabled=true;status.Text="后台尚未安全停止，程序仍运行。请稍后重试，不要删除数据。";});
        });
    }
    [STAThread] static void Main() {Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);Application.Run(new Launcher());}
}
