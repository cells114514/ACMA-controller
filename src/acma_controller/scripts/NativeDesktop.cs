using System.Reflection.Emit;
using System.Reflection;
using System.Windows.Forms;
using System.Drawing;
using System.Drawing.Imaging;
using System;
using System.IO;
using System.Diagnostics;
using System.Threading;
using System.Text;
using System.Runtime.InteropServices;
using System.Security.Cryptography;

public static class NativeDesktop
{
    [DllImport("Ws2_32.dll", SetLastError = true)]
    static extern IntPtr socket(int family, int type, int protocol);
    [DllImport("Ws2_32.dll", SetLastError = true)]
    static extern int connect(IntPtr fd, byte[] addr, int size);
    [DllImport("Ws2_32.dll", SetLastError = true)]
    static extern int recv(IntPtr fd, IntPtr buffer, int count, int flags);
    [DllImport("Ws2_32.dll", SetLastError = true)]
    static extern int send(IntPtr fd, IntPtr buffer, int count, int flags);
    [DllImport("Ws2_32.dll", SetLastError = true)]
    static extern int setsockopt(IntPtr fd, int level, int name, ref int data, int len);
    [DllImport("Ws2_32.dll")]
    static extern int closesocket(IntPtr fd);
    [DllImport("winmm.dll")]
    static extern int timeBeginPeriod(int ms);
    [DllImport("winmm.dll")]
    static extern int timeEndPeriod(int ms);
    static void Fail(string stage)
    {
        throw new IOException(stage + " WSA " + Marshal.GetLastWin32Error());
    }

    static long Us()
    {
        return (long)(Stopwatch.GetTimestamp() * (1000000.0 / Stopwatch.Frequency));
    }

    static void Transfer(IntPtr fd, byte[] b, bool write)
    {
        if (b.Length == 0)
            return;
        var pin = GCHandle.Alloc(b, GCHandleType.Pinned);
        try
        {
            for (int i = 0; i < b.Length;)
            {
                IntPtr buf = IntPtr.Add(pin.AddrOfPinnedObject(), i);
                int n = write ? send(fd, buf, b.Length - i, 0) : recv(fd, buf, b.Length - i, 0);
                if (n == 0)
                    throw new EndOfStreamException("peer closed");
                if (n < 0)
                    Fail(write ? "send" : "recv");
                i += n;
            }
        }
        finally
        {
            pin.Free();
        }
    }

    static IntPtr Open(string service, string generation, string key, int lane)
    {
        bool warm = System.Net.Sockets.Socket.OSSupportsIPv4;
        IntPtr fd = socket(34, 1, 1);
        if (fd.ToInt64() == -1)
            Fail("socket");
        try
        {
            var address = new byte[36];
            address[0] = 34;
            new Guid("A42E7CDA-D03F-480C-9CC2-A4DE20ABB878").ToByteArray().CopyTo(address, 4);
            new Guid(service).ToByteArray().CopyTo(address, 20);
            int timeout = 7000;
            if (setsockopt(fd, 65535, 0x1005, ref timeout, 4) != 0)
                Fail("send timeout");
            if (setsockopt(fd, 65535, 0x1006, ref timeout, 4) != 0)
                Fail("recv timeout");
            if (connect(fd, address, address.Length) != 0)
                Fail("connect");
            var challenge = new byte[49];
            Transfer(fd, challenge, false);
            byte[] gen = Convert.FromBase64String(generation);
            for (int i = 0; i < 16; i++)
                if (challenge[i] != gen[i])
                    throw new IOException("stale generation");
            if (challenge[16] != lane)
                throw new IOException("lane mismatch");
            using (var h = new HMACSHA256(Convert.FromBase64String(key)))
            {
                var src = new byte[50];
                challenge.CopyTo(src, 1);
                src[0] = 71;
                Transfer(fd, h.ComputeHash(src), true);
                src[0] = 72;
                byte[] expected = h.ComputeHash(src), actual = new byte[32];
                Transfer(fd, actual, false);
                int diff = 0;
                for (int i = 0; i < 32; i++)
                    diff |= actual[i] ^ expected[i];
                if (diff != 0)
                    throw new IOException("host mismatch");
            }

            return fd;
        }
        catch
        {
            closesocket(fd);
            throw;
        }
    }

    static IntPtr ctrl, frames;
    static object writeCtrl = new object (), writeFrame;
    static volatile int current;
    static string failed;
    static uint[] table = new uint[256];
    static uint Crc(byte[] b)
    {
        uint c = 0xffffffff;
        foreach (byte v in b)
            c = table[(int)(v ^ (c & 255))] ^ (c >> 8);
        return c ^ 0xffffffff;
    }

    static byte[] empty = new byte[0];
    static void Packet(bool frame, int kind, int seq, int aux, long a, long b, byte[] bytes, uint crc)
    {
        byte[] head = new byte[40];
        BitConverter.GetBytes(0x31305648).CopyTo(head, 0);
        BitConverter.GetBytes(kind).CopyTo(head, 4);
        BitConverter.GetBytes(seq).CopyTo(head, 8);
        BitConverter.GetBytes(bytes.Length).CopyTo(head, 12);
        BitConverter.GetBytes(aux).CopyTo(head, 16);
        BitConverter.GetBytes(a).CopyTo(head, 20);
        BitConverter.GetBytes(b).CopyTo(head, 28);
        BitConverter.GetBytes(crc).CopyTo(head, 36);
        lock (frame ? writeFrame : writeCtrl)
        {
            var fd = frame ? frames : ctrl;
            Transfer(fd, head, true);
            Transfer(fd, bytes, true);
        }
    }

    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")]
    static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint desired);
    [DllImport("user32.dll")]
    static extern bool CloseDesktop(IntPtr h);
    [DllImport("user32.dll")]
    static extern bool GetUserObjectInformation(IntPtr handle, int idx, StringBuilder text, int length, out int needed);
    [DllImport("kernel32.dll")]
    static extern uint WTSGetActiveConsoleSessionId();
    static void SessionCheck()
    {
        if (Process.GetCurrentProcess().SessionId != (int)WTSGetActiveConsoleSessionId())
            throw new IOException("interactive session changed");
        IntPtr input = OpenInputDesktop(0, false, 1);
        if (input == IntPtr.Zero)
            throw new IOException("no input desktop");
        try
        {
            int needed;
            StringBuilder name = new StringBuilder(256);
            if (!GetUserObjectInformation(input, 2, name, 512, out needed) || !String.Equals(name.ToString(), "Default", StringComparison.OrdinalIgnoreCase))
                throw new IOException("desktop is not default");
        }
        finally
        {
            CloseDesktop(input);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    struct MouseInput
    {
        public int dx, dy;
        public uint data, flags, ms;
        public IntPtr extra;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct Inp
    {
        public uint type;
        public MouseInput mouse;
    }

    [DllImport("user32.dll")]
    static extern uint SendInput(uint n, Inp[] input, int size);
    [DllImport("user32.dll")]
    static extern IntPtr WindowFromPoint(Point p);
    public class UiaBridge : ITypeLibImporterNotifySink
    {
        [DllImport("oleaut32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
        static extern void LoadTypeLibEx(string file, int kind, [MarshalAs(UnmanagedType.Interface)] out object lib);
        public Assembly ResolveRef(object t)
        {
            return null;
        }

        public void ReportEvent(ImporterEventKind k, int n, string s)
        {
        }

        public static Assembly Get()
        {
            object t;
            LoadTypeLibEx(Environment.SystemDirectory + @"\UIAutomationCore.dll", 2, out t);
            return new TypeLibConverter().ConvertTypeLibToAssembly(t, "UiLocal.dll", TypeLibImporterFlags.None, new UiaBridge(), null, null, "LocalUI", null);
        }

        public static object Call(Type t, object obj, string name, params object[] args)
        {
            return t.GetMethod(name).Invoke(obj, args);
        }
    }

    [DllImport("user32.dll")]
    static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    static extern int GetWindowThreadProcessId(IntPtr h, out int p);
    static Process app;
    static IntPtr hw;
    static Assembly asm;
    static object ui;
    static Type T(string s)
    {
        return asm.GetType("LocalUI." + s);
    }

    static object C(string t, object o, string m, params object[] args)
    {
        return UiaBridge.Call(T(t), o, m, args);
    }

    static object E(object o, string m, params object[] args)
    {
        return C("IUIAutomationElement", o, m, args);
    }

    static bool Own(IntPtr h)
    {
        int pid;
        GetWindowThreadProcessId(h, out pid);
        return app != null && !app.HasExited && pid == app.Id;
    }

    static volatile bool ending;
    static Thread feed;

    static long lastChange;
    class Shot
    {
        public Bitmap image;
        public byte[] tiles = new byte[0];
    }

    [DllImport("kernel32.dll")]
    static extern uint SetThreadExecutionState(uint flags);
    static void EndFeed()
    {
        ending = true;
        if (feed != null && !feed.Join(1800))
            throw new IOException("feed drain");
        feed = null;
    }

    // DXGI acquisition is independent of COM enumeration and command processing.
    static void BeginFeed()
    {
        ending = false;
        lastChange = 0;
        failed = null;
        SetThreadExecutionState(2);
        using (var b = new Bitmap(1024, 768))
        using (var g = Graphics.FromImage(b))
            g.CopyFromScreen(0, 0, 0, 0, b.Size);
        feed = new Thread(delegate ()
        {
            previous = Marshal.AllocHGlobal(3145728);
            try
            {
                using (var dx = new Dx())
                {
                    int seq = 0;
                    long next = Us(), beat = 0;
                    while (!ending)
                    {
                        if (Us() < next)
                        {
                            Thread.Sleep(1);
                            continue;
                        }

                        long stamp = Us();
                        next = stamp + 66667;
                        CheckFocus();
                        Shot s = new Shot();
                        s.image = new Bitmap(1024, 768, PixelFormat.Format32bppRgb);
                        try
                        {
                            long present = dx.Read(s.image);
                            if (ending)
                                break;
                            CheckFocus();
                            long pending = Interlocked.Read(ref refreshAfter);
                            // A successful unchanged DXGI acquisition is still a real observation.
                            // Force a baseline after readback and periodically even when no tiles differ.
                            bool baseline = (pending > 0 && stamp >= pending) || seq == 0 || Us() - lastChange > 180000;
                            bool forced = present < 0 && baseline;
                            if (forced)
                            {
                                stamp = Us();
                                using (var g = Graphics.FromImage(s.image))
                                    g.CopyFromScreen(0, 0, 0, 0, s.image.Size);
                                CheckFocus();
                                Diff(s, 0);
                            }

                            if (!forced && (present < 0 || !Diff(s, baseline ? 0 : seq)))
                            {
                                if (seq != 0 && Us() - beat >= 90000)
                                {
                                    lock (writeFrame)
                                        Packet(true, 7, ++current, 0, stamp, Us(), new byte[] { 255 }, Crc(new byte[] { 255 }));
                                    beat = Us();
                                }

                                continue;
                            }

                            using (var m = new MemoryStream())
                            {
                                if (stamp >= pending)
                                    Interlocked.CompareExchange(ref refreshAfter, 0, pending);
                                m.WriteByte(forced ? (byte)253 : (byte)s.tiles.Length);
                                m.Write(s.tiles, 0, s.tiles.Length);
                                s.image.Save(m, ImageFormat.Jpeg);
                                var bytes = m.ToArray();
                                lock (writeFrame)
                                {
                                    Packet(true, 7, ++current, 0, stamp, Us(), bytes, Crc(bytes));
                                    lastChange = Us();
                                }

                                seq++;
                                beat = Us();
                            }
                        }
                        finally
                        {
                            s.image.Dispose();
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                failed = ex.Message;
                try
                {
                    lock (writeFrame)
                        Packet(true, 9, ++current, 0, Us(), Us(), empty, 0);
                }
                catch
                {
                }
            }
            finally
            {
                Marshal.FreeHGlobal(previous);
            }
        });
        feed.IsBackground = true;
        feed.Start();
    }

    [DllImport("msvcrt.dll", CallingConvention = CallingConvention.Cdecl)]
    static extern int memcmp(IntPtr a, IntPtr b, UIntPtr len);
    static IntPtr previous;
    static bool Diff(Shot s, int seq)
    {
        var r = new Rectangle(0, 0, 1024, 768);
        var bits = s.image.LockBits(r, ImageLockMode.ReadOnly, PixelFormat.Format32bppRgb);
        var changed = new System.Collections.Generic.List<byte>();
        try
        {
            if (bits.Stride != 4096)
                throw new IOException("unexpected pitch");
            if (seq > 0 && memcmp(previous, bits.Scan0, (UIntPtr)3145728) == 0)
                return false;
            if (seq % 45 != 0)
            {
                for (int tile = 0; tile < 192; tile++)
                {
                    int offset = (tile / 16) * 64 * 4096 + (tile % 16) * 256;
                    for (int y = 0; y < 64; y++, offset += 4096)
                        if (memcmp(IntPtr.Add(previous, offset), IntPtr.Add(bits.Scan0, offset), (UIntPtr)256) != 0)
                        {
                            changed.Add((byte)tile);
                            break;
                        }
                }
            }

            CopyFrame(previous, bits.Scan0, (UIntPtr)3145728);
        }
        finally
        {
            s.image.UnlockBits(bits);
        }

        if (changed.Count > 0 && changed.Count < 160)
        {
            int h = (changed.Count + 15) / 16 * 64;
            var atlas = new Bitmap(1024, h, PixelFormat.Format32bppRgb);
            using (var g = Graphics.FromImage(atlas))
            {
                for (int i = 0; i < changed.Count; i++)
                {
                    int j = changed[i];
                    g.DrawImage(s.image, new Rectangle((i % 16) * 64, (i / 16) * 64, 64, 64), new Rectangle((j % 16) * 64, (j / 16) * 64, 64, 64), GraphicsUnit.Pixel);
                }
            }

            s.image.Dispose();
            s.image = atlas;
            s.tiles = changed.ToArray();
        }

        return true;
    }

    [DllImport("kernel32.dll", EntryPoint = "RtlMoveMemory")]
    static extern void CopyFrame(IntPtr dest, IntPtr src, UIntPtr n);
    sealed class Dx : IDisposable
    {
        [DllImport("d3d11.dll")]
        static extern int D3D11CreateDevice(IntPtr a, int t, IntPtr m, int f, IntPtr levels, int count, int sdk, out IntPtr d, out int level, out IntPtr c);
        delegate int Adapter(IntPtr p, out IntPtr a);
        delegate int Output(IntPtr p, int n, out IntPtr o);
        delegate int Dup(IntPtr p, IntPtr d, out IntPtr u);
        delegate int Next(IntPtr p, int ms, IntPtr info, out IntPtr r);
        static T Call<T>(IntPtr p, int slot)
        {
            return (T)(object)Marshal.GetDelegateForFunctionPointer(Marshal.ReadIntPtr(Marshal.ReadIntPtr(p), slot * IntPtr.Size), typeof(T));
        }

        delegate void Description(IntPtr p, [Out, MarshalAs(UnmanagedType.LPArray, SizeConst = 11)] int[] desc);
        delegate int Texture(IntPtr p, [In] int[] desc, IntPtr init, out IntPtr stage);
        delegate void CopyResource(IntPtr p, IntPtr dest, IntPtr src);
        delegate int MapTex(IntPtr p, IntPtr stage, int idx, int mode, int flags, out Mapped data);
        delegate void UnmapTex(IntPtr p, IntPtr stage, int idx);
        delegate int ReleaseImage(IntPtr p);
        [StructLayout(LayoutKind.Sequential)]
        struct Mapped
        {
            public IntPtr pixels;
            public int pitch, depth;
        }

        IntPtr d, c, dev, a, o, o1, u, stage;
        IntPtr info = Marshal.AllocHGlobal(128);
        static void CheckDx(int hr)
        {
            if (hr < 0)
                throw new IOException("DXGI " + hr.ToString("X8"));
        }

        public Dx()
        {
            IntPtr z = IntPtr.Zero;
            int level;
            CheckDx(D3D11CreateDevice(z, 1, z, 0, z, 0, 7, out d, out level, out c));
            Guid g = new Guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c");
            CheckDx(Marshal.QueryInterface(d, ref g, out dev));
            CheckDx(Call<Adapter>(dev, 7)(dev, out a));
            CheckDx(Call<Output>(a, 7)(a, 0, out o));
            g = new Guid("00cddea8-939b-4b83-a340-a685226666cc");
            CheckDx(Marshal.QueryInterface(o, ref g, out o1));
            CheckDx(Call<Dup>(o1, 22)(o1, d, out u));
        }

        public long Read(Bitmap img)
        {
            IntPtr resource, tex = IntPtr.Zero;
            int hr = Call<Next>(u, 8)(u, 100, info, out resource);
            if (hr == unchecked((int)0x887A0027))
                return -1;
            CheckDx(hr);
            try
            {
                Guid g = new Guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c");
                CheckDx(Marshal.QueryInterface(resource, ref g, out tex));
                if (stage == IntPtr.Zero)
                {
                    int[] desc = new int[11];
                    Call<Description>(tex, 10)(tex, desc);
                    if (desc[0] != 1024 || desc[1] != 768 || desc[4] != 87)
                        throw new IOException("texture format");
                    desc[7] = 3;
                    desc[8] = 0;
                    desc[9] = 0x20000;
                    desc[10] = 0;
                    CheckDx(Call<Texture>(d, 5)(d, desc, IntPtr.Zero, out stage));
                }

                Call<CopyResource>(c, 47)(c, stage, tex);
                Mapped data;
                CheckDx(Call<MapTex>(c, 14)(c, stage, 0, 1, 0, out data));
                try
                {
                    var dst = img.LockBits(new Rectangle(0, 0, 1024, 768), ImageLockMode.WriteOnly, PixelFormat.Format32bppRgb);
                    try
                    {
                        if (dst.Stride != 4096 || data.pitch < 4096)
                            throw new IOException("pitch");
                        if (data.pitch == 4096)
                            Move(dst.Scan0, data.pixels, (UIntPtr)3145728);
                        else
                            for (int y = 0; y < 768; y++)
                                Move(IntPtr.Add(dst.Scan0, y * 4096), IntPtr.Add(data.pixels, y * data.pitch), (UIntPtr)4096);
                    }
                    finally
                    {
                        img.UnlockBits(dst);
                    }
                }
                finally
                {
                    Call<UnmapTex>(c, 15)(c, stage, 0);
                }

                return (long)(Marshal.ReadInt64(info) * 1000000.0 / Stopwatch.Frequency);
            }
            finally
            {
                if (tex != IntPtr.Zero)
                    Marshal.Release(tex);
                Marshal.Release(resource);
                CheckDx(Call<ReleaseImage>(u, 14)(u));
            }
        }

        [DllImport("kernel32.dll", EntryPoint = "RtlMoveMemory")]
        static extern void Move(IntPtr dest, IntPtr source, UIntPtr length);
        public void Dispose()
        {
            foreach (IntPtr p in new[]
            {
                stage,
                u,
                o1,
                o,
                a,
                dev,
                c,
                d
            }

            )
                if (p != IntPtr.Zero)
                    Marshal.Release(p);
            Marshal.FreeHGlobal(info);
        }
    }

    static volatile int activeCommand;
    static ManualResetEvent stateChanged = new ManualResetEvent(false);
    static long refreshAfter;
    static Subscription watcher;
    // Bind event sinks to the guest UIAutomationCore type library at runtime.
    public class Subscription
    {
        volatile bool live;
        int pid;
        IntPtr handle;
        object hook(bool prop)
        {
            Type it = T(prop ? "IUIAutomationPropertyChangedEventHandler" : "IUIAutomationEventHandler");
            var m = it.GetMethods()[0];
            var a = AppDomain.CurrentDomain.DefineDynamicAssembly(new AssemblyName("Sub" + Guid.NewGuid().ToString("N")), AssemblyBuilderAccess.Run);
            var t = a.DefineDynamicModule("M").DefineType("Sink", TypeAttributes.Public, typeof(Subscription), new Type[] { it });
            var f = t.DefineMethod(m.Name, MethodAttributes.Public | MethodAttributes.Virtual, m.ReturnType, Array.ConvertAll(m.GetParameters(), p => p.ParameterType));
            var g = f.GetILGenerator();
            g.Emit(OpCodes.Ldarg_0);
            g.Emit(OpCodes.Ldarg_1);
            g.Emit(OpCodes.Ldarg_2);
            if (prop)
                g.Emit(OpCodes.Ldarg_3);
            else
                g.Emit(OpCodes.Ldstr, "True");
            g.Emit(OpCodes.Call, typeof(Subscription).GetMethod("Emit"));
            g.Emit(OpCodes.Ret);
            t.DefineMethodOverride(f, m);
            var sink = (Subscription)Activator.CreateInstance(t.CreateType());
            sink.pid = pid;
            sink.handle = handle;
            sink.live = true;
            return sink;
        }

        object ev, pr;
        public void Begin()
        {
            asm = UiaBridge.Get();
            ui = Activator.CreateInstance(T("CUIAutomationClass"));
            pid = app.Id;
            handle = hw;
            object root = C("IUIAutomation", ui, "ElementFromHandle", hw), scope = Enum.ToObject(T("TreeScope"), 7);
            ev = hook(false);
            pr = hook(true);
            C("IUIAutomation", ui, "AddAutomationEventHandler", 20012, root, scope, null, ev);
            C("IUIAutomation", ui, "AddPropertyChangedEventHandler", root, scope, null, pr, new int[] { 30079, 30086, 30075 });
        }

        public void End()
        {
            if (ev != null)
                ((Subscription)ev).live = false;
            if (pr != null)
                ((Subscription)pr).live = false;
            if (ui != null)
                C("IUIAutomation", ui, "RemoveAllEventHandlers");
        }

        public void Emit(object el, int kind, object value)
        {
            long stamp = Us();
            int token = activeCommand;
            if (!live)
                return;
            try
            {
                if ((int)E(el, "get_CurrentProcessId") != pid)
                    return;
                int type = (int)E(el, "get_CurrentControlType");
                string label = type == 50032 ? "window" : (string)E(el, "get_CurrentName");
                if (kind == 30086 && String.IsNullOrEmpty(Convert.ToString(value)))
                    value = E(el, "GetCurrentPropertyValue", kind);
                string msg = pid + "|" + handle + "|" + token + "|" + kind + "|" + type + "|" + Convert.ToBase64String(Encoding.UTF8.GetBytes(label)) + "|" + value;
                byte[] payload = Encoding.UTF8.GetBytes(" " + msg);
                payload[0] = 254;
                lock (writeFrame)
                {
                    if (live)
                    {
                        Packet(true, 7, ++current, 0, stamp, Us(), payload, Crc(payload));
                        if (token == activeCommand && ((kind == 20012 && (type == 50019 || type == 50024)) || (kind == 30086 && type == 50002)))
                            stateChanged.Set();
                    }
                }
            }
            catch (Exception)
            {
                Interlocked.Increment(ref callbackErrors);
            }
        }
    }

    static int callbackErrors;
    static void CheckFocus()
    {
        SessionCheck();
        if (GetForegroundWindow() != hw || !Own(hw))
            throw new IOException("foreground changed");
    }

    sealed class Target
    {
        public string Label, Value;
        public int Type;
        public Rectangle Box;
    }

    static System.Collections.Generic.List<Target> targets = new System.Collections.Generic.List<Target>();
    static int snapshot;
    static long observed;
    static Rectangle Bounds(object el)
    {
        var b = E(el, "get_CurrentBoundingRectangle");
        var t = b.GetType();
        return Rectangle.FromLTRB((int)t.GetField("left").GetValue(b), (int)t.GetField("top").GetValue(b), (int)t.GetField("right").GetValue(b), (int)t.GetField("bottom").GetValue(b));
    }

    static string Meta(int id)
    {
        CheckFocus();
        snapshot = 0;
        targets.Clear();
        object root = C("IUIAutomation", ui, "ElementFromHandle", hw);
        object arr = E(root, "FindAll", Enum.ToObject(T("TreeScope"), 4), C("IUIAutomation", ui, "CreateTrueCondition"));
        int n = (int)C("IUIAutomationElementArray", arr, "get_Length");
        if (n > 640)
            throw new IOException("UIA scope too large");
        var sb = new StringBuilder();
        sb.AppendLine(app.Id + "|" + hw + "|" + Convert.ToBase64String(Encoding.UTF8.GetBytes(app.ProcessName)) + "|" + callbackErrors);
        for (int j = 0; j < n; j++)
        {
            object el = C("IUIAutomationElementArray", arr, "GetElement", j);
            int k = (int)E(el, "get_CurrentControlType");
            if (k != 50019 && k != 50002 && k != 50024)
                continue;
            if (Convert.ToBoolean(E(el, "get_CurrentIsOffscreen")) || !Convert.ToBoolean(E(el, "get_CurrentIsEnabled")))
                continue;
            string label = (string)E(el, "get_CurrentName") ?? "";
            Rectangle b = Bounds(el);
            if (b.X < 0 || b.Y < 0 || b.Right > 1024 || b.Bottom > 768 || b.Width < 8 || b.Height < 8)
                continue;
            string state = Convert.ToString(E(el, "GetCurrentPropertyValue", k == 50002 ? 30086 : 30079));
            targets.Add(new Target { Label = label, Type = k, Box = b, Value = state });
            sb.AppendLine(k + "|" + b.X + "|" + b.Y + "|" + b.Width + "|" + b.Height + "|" + state + "|" + Convert.ToBase64String(Encoding.UTF8.GetBytes(label)));
        }

        CheckFocus();
        observed = Us();
        snapshot = id;
        return sb.ToString();
    }

    [DllImport("user32.dll")]
    static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    static void Click(int prior, int index)
    {
        CheckFocus();
        if (failed != null || Us() - observed > 500000 || prior != snapshot || index < 0 || index >= targets.Count)
            throw new IOException("expired target");
        snapshot = 0;
        Target target = targets[index];
        Rectangle b = target.Box;
        var pt = new Point(b.X + b.Width / 2, b.Y + b.Height / 2);
        if (GetAncestor(WindowFromPoint(pt), 2) != hw || !Own(WindowFromPoint(pt)))
            throw new IOException("occluded");
        var ty = T("IUIAutomation").GetMethod("ElementFromPoint").GetParameters()[0].ParameterType;
        object point = Activator.CreateInstance(ty);
        ty.GetField("x").SetValue(point, pt.X);
        ty.GetField("y").SetValue(point, pt.Y);
        object el = C("IUIAutomation", ui, "ElementFromPoint", point);
        if ((int)E(el, "get_CurrentProcessId") != app.Id || (int)E(el, "get_CurrentControlType") != target.Type || (string)E(el, "get_CurrentName") != target.Label || Bounds(el) != b || !Convert.ToBoolean(E(el, "get_CurrentIsEnabled")))
            throw new IOException("hit changed");
        if (Convert.ToString(E(el, "GetCurrentPropertyValue", target.Type == 50002 ? 30086 : 30079)) != target.Value)
            throw new IOException("state changed");
        if (Control.MouseButtons != MouseButtons.None || Control.ModifierKeys != Keys.None)
            throw new IOException("input busy");
        Cursor.Position = pt;
        CheckFocus();
        if (Cursor.Position != pt || GetAncestor(WindowFromPoint(pt), 2) != hw || !Own(WindowFromPoint(pt)))
            throw new IOException("changed");
        var input = new Inp[2];
        input[0].mouse.flags = 2;
        input[1].mouse.flags = 4;
        attempted = true;
        if (SendInput(2, input, Marshal.SizeOf(typeof(Inp))) != 2)
            throw new IOException("partial input");
    }

    static bool attempted;
    // Positive prior binds a single click to the last UIA snapshot. The control
    // ACK only records injection. The later data packet carries the independent read.
    static void Step(int id, int prior, int index)
    {
        long start = Us(), sent = 0;
        bool ack = false;
        byte[] body;
        attempted = false;
        try
        {
            string signal = "read";
            if (prior > 0)
            {
                stateChanged.Reset();
                activeCommand = id;
                Click(prior, index);
                sent = Us();
                Packet(false, 6, id, app.Id, start, sent, empty, 0);
                ack = true;
                signal = stateChanged.WaitOne(300) ? "uia" : "timeout";
            }

            string meta = Meta(id);
            if (prior > 0)
                Interlocked.Exchange(ref refreshAfter, Us());
            body = Encoding.UTF8.GetBytes(signal + "\n" + meta);
        }
        catch (Exception ex)
        {
            body = Encoding.UTF8.GetBytes("ERR " + ex.GetBaseException().Message);
        }

        lock (writeFrame)
            Packet(true, 7, ++current, id, start, Us(), body, Crc(body));
        if (!ack)
            Packet(false, 6, id, attempted ? 2 : 0, start, Us(), empty, 0);
    }

    public static string Run(string service, string generation, string key, int pid, long window)
    {
        if (app != null)
            throw new IOException("one process per session");
        SetProcessDPIAware();
        app = Process.GetProcessById(pid);
        hw = new IntPtr(window);
        CheckFocus();
        if (Screen.AllScreens.Length != 1 || Screen.PrimaryScreen.Bounds != new Rectangle(0, 0, 1024, 768))
            throw new IOException("requires 1024x768");
        for (uint i = 0; i < 256; i++)
        {
            uint c = i;
            for (int j = 0; j < 8; j++)
                c = ((c & 1) > 0) ? (0xedb88320 ^ (c >> 1)) : (c >> 1);
            table[(int)i] = c;
        }

        int calls = 0;
        timeBeginPeriod(1);
        try
        {
            ctrl = Open(service, generation, key, 0);
            frames = Open(service, generation, key, 1);
            writeFrame = new object ();
            watcher = new Subscription();
            watcher.Begin();
            BeginFeed();
            while (true)
            {
                byte[] head = new byte[40];
                Transfer(ctrl, head, false);
                long arrived = Us();
                int op = BitConverter.ToInt32(head, 4), id = BitConverter.ToInt32(head, 8);
                if (BitConverter.ToInt32(head, 0) != 0x31305648 || BitConverter.ToInt32(head, 12) != 0 || id != ++calls)
                    throw new IOException("invalid command");
                if (op == 9)
                {
                    Step(id, BitConverter.ToInt32(head, 16), (int)BitConverter.ToInt64(head, 20));
                    continue;
                }

                if (op != 2 && op != 5)
                    throw new IOException("unsupported command");
                Packet(false, 6, id, 0, arrived, Us(), empty, 0);
                if (op == 5)
                    return "CLOSED commands=" + calls;
            }
        }
        finally
        {
            try
            {
                if (watcher != null)
                    watcher.End();
                EndFeed();
            }
            finally
            {
                if (frames != IntPtr.Zero)
                    closesocket(frames);
                if (ctrl != IntPtr.Zero)
                    closesocket(ctrl);
                timeEndPeriod(1);
                app.Dispose();
            }
        }
    }
}
