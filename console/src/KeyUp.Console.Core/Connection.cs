// SPDX-License-Identifier: GPL-2.0-only
namespace KeyUp.Console.Core;

/// <summary>Which URLs to try, in order, for a console's settings and tunnel state.</summary>
public static class ConnectionPlan
{
    /// <summary>Where to connect, in order: the preferred server (a redirect's target, else the home server),
    /// then the other servers of a cluster; each through the tunnel, then over HTTPS.</summary>
    public static List<(string Url, string Transport)> Order(ConsoleSettings s, bool tunnelUp, int preferIndex = 0)
    {
        var servers = new List<(string Tunnel, string Public, int Index)> { (s.TunnelUrl, s.PublicUrl, 0) };
        foreach (var e in s.Servers)
            if (!servers.Any(x => x.Public == e.PublicUrl && x.Tunnel == e.TunnelUrl))
                servers.Add((e.TunnelUrl, e.PublicUrl, e.Index));
        if (preferIndex > 0)
            servers = servers.OrderBy(x => x.Index == preferIndex ? 0 : 1).ToList();
        var o = new List<(string, string)>();
        foreach (var (tun, pub, _) in servers)
        {
            if (s.Transport != TransportPreference.Https && tunnelUp && tun.Length > 0) o.Add((tun, "wireguard"));
            if (s.Transport != TransportPreference.Tunnel && pub.Length > 0) o.Add((pub, "https"));
        }
        return o.Distinct().ToList();
    }

    /// <summary>Hand the tunnel to the KeyUp Tunnel service (private key encrypted for this machine).</summary>
    public static long RequestTunnel(ConsoleSettings s, bool enabled)
    {
        var spec = s.PlainTunnel();
        spec.PrivateKey = Secret.ProtectForMachine(spec.PrivateKey);
        var serial = DateTime.UtcNow.Ticks;
        TunnelHandoff.WriteRequest(new TunnelHandoff.Request { Enabled = enabled && spec.IsComplete, Spec = spec,
                                                              Serial = serial });
        return serial;
    }
}
