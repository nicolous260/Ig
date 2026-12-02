import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:webview_flutter/webview_flutter.dart';

const kBg = Color(0xFF0B0B0D);
const kPanel = Color(0xFF141418);
const kAccent = Color(0xFFE1306C);

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SystemChrome.setSystemUIOverlayStyle(const SystemUiOverlayStyle(
    statusBarColor: Colors.transparent,
    statusBarIconBrightness: Brightness.light,
    systemNavigationBarColor: kBg,
    systemNavigationBarIconBrightness: Brightness.light,
  ));
  runApp(const IgServeApp());
}

class IgServeApp extends StatelessWidget {
  const IgServeApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'IGSERVE',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: kBg,
        colorScheme: const ColorScheme.dark(primary: kAccent, surface: kPanel),
      ),
      home: const Home(),
    );
  }
}

class Home extends StatefulWidget {
  const Home({super.key});

  @override
  State<Home> createState() => _HomeState();
}

class _HomeState extends State<Home> {
  String? _server;
  String _password = '';
  WebViewController? _ctl;
  bool _loading = true;
  String? _error;
  String? _pendingUrl;

  static const _share = MethodChannel('igserve/share');
  static final _igRe = RegExp(r'https?://(www\.|m\.)?instagram\.com/\S+');

  @override
  void initState() {
    super.initState();
    _share.setMethodCallHandler((call) async {
      if (call.method == 'share') _onShare(call.arguments as String?);
    });
    _boot();
  }

  String? _extract(String? text) {
    if (text == null) return null;
    final m = _igRe.firstMatch(text);
    return m?.group(0);
  }

  // Called when the user shares an Instagram link to this app.
  void _onShare(String? text) {
    final url = _extract(text);
    if (url == null) return;
    if (_server == null || _server!.isEmpty) {
      _pendingUrl = url;
    } else {
      _load(url);
    }
  }

  Future<void> _boot() async {
    final p = await SharedPreferences.getInstance();
    _server = p.getString('server');
    _password = p.getString('pw') ?? '';
    try {
      _pendingUrl = _extract(await _share.invokeMethod<String>('initial'));
    } catch (_) {}
    if (_server == null || _server!.isEmpty) {
      WidgetsBinding.instance.addPostFrameCallback((_) => _settings());
    } else {
      final u = _pendingUrl;
      _pendingUrl = null;
      _load(u);
    }
  }

  String _normalize(String s) {
    s = s.trim();
    if (s.isEmpty) return s;
    if (!s.startsWith('http://') && !s.startsWith('https://')) s = 'http://$s';
    while (s.endsWith('/')) {
      s = s.substring(0, s.length - 1);
    }
    return s;
  }

  void _load([String? saveUrl]) {
    final server = _server!;
    final start = saveUrl == null
        ? server
        : '$server/?url=${Uri.encodeComponent(saveUrl)}';
    final host = Uri.parse(server).host;
    final ctl = WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(kBg)
      ..setNavigationDelegate(NavigationDelegate(
        onPageStarted: (_) {
          if (mounted) setState(() => _loading = true);
        },
        onPageFinished: (_) {
          if (mounted) setState(() => _loading = false);
        },
        onWebResourceError: (e) {
          if (e.isForMainFrame ?? true) {
            if (mounted) {
              setState(() {
                _loading = false;
                _error = e.description;
              });
            }
          }
        },
        onHttpAuthRequest: (req) {
          if (_password.isNotEmpty) {
            req.onProceed(WebViewCredential(user: 'igserve', password: _password));
          } else {
            req.onCancel();
          }
        },
        onNavigationRequest: (r) {
          final u = Uri.tryParse(r.url);
          if (u == null) return NavigationDecision.prevent;
          // Downloads go to the system browser/download manager.
          if (u.queryParameters['dl'] == '1') {
            var out = u;
            if (_password.isNotEmpty && u.host == host) {
              out = u.replace(userInfo: 'igserve:$_password');
            }
            launchUrl(out, mode: LaunchMode.externalApplication);
            return NavigationDecision.prevent;
          }
          // Anything off-server (the "Original" Instagram link) opens externally.
          if (r.isMainFrame && u.host != host) {
            launchUrl(u, mode: LaunchMode.externalApplication);
            return NavigationDecision.prevent;
          }
          return NavigationDecision.navigate;
        },
      ))
      ..loadRequest(Uri.parse(start));
    setState(() {
      _ctl = ctl;
      _error = null;
      _loading = true;
    });
  }

  Future<void> _settings() async {
    final serverC = TextEditingController(text: _server ?? '');
    final pwC = TextEditingController(text: _password);
    final firstRun = _server == null || _server!.isEmpty;
    final ok = await showDialog<bool>(
      context: context,
      barrierDismissible: !firstRun,
      builder: (ctx) => AlertDialog(
        backgroundColor: kPanel,
        title: const Text('Server'),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          TextField(
            controller: serverC,
            keyboardType: TextInputType.url,
            autocorrect: false,
            decoration: const InputDecoration(
                labelText: 'Server URL', hintText: 'http://your-vps:8080'),
          ),
          const SizedBox(height: 8),
          TextField(
            controller: pwC,
            obscureText: true,
            decoration: const InputDecoration(
                labelText: 'Password (if IG_PASSWORD is set)'),
          ),
        ]),
        actions: [
          if (!firstRun)
            TextButton(
                onPressed: () => Navigator.pop(ctx, false),
                child: const Text('Cancel')),
          FilledButton(
              onPressed: () => Navigator.pop(ctx, true),
              child: const Text('Save')),
        ],
      ),
    );
    if (ok == true && serverC.text.trim().isNotEmpty) {
      final p = await SharedPreferences.getInstance();
      _server = _normalize(serverC.text);
      _password = pwC.text;
      await p.setString('server', _server!);
      await p.setString('pw', _password);
      final u = _pendingUrl;
      _pendingUrl = null;
      _load(u);
    } else if (firstRun) {
      _settings();
    }
  }

  @override
  Widget build(BuildContext context) {
    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) async {
        if (didPop) return;
        final c = _ctl;
        if (c != null && await c.canGoBack()) {
          c.goBack();
        } else {
          SystemNavigator.pop();
        }
      },
      child: Scaffold(
        body: SafeArea(
          child: Stack(children: [
            if (_ctl != null && _error == null) WebViewWidget(controller: _ctl!),
            if (_error != null) _errorView(),
            if (_loading && _error == null)
              const Positioned(
                  top: 0,
                  left: 0,
                  right: 0,
                  child: LinearProgressIndicator(minHeight: 2, color: kAccent)),
            Positioned(
              top: 6,
              right: 6,
              child: Opacity(
                opacity: 0.45,
                child: IconButton(
                    iconSize: 20,
                    icon: const Icon(Icons.settings),
                    onPressed: _settings),
              ),
            ),
          ]),
        ),
      ),
    );
  }

  Widget _errorView() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(24),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          const Icon(Icons.cloud_off, size: 48, color: Colors.white54),
          const SizedBox(height: 12),
          Text("Can't reach $_server",
              textAlign: TextAlign.center,
              style: const TextStyle(fontWeight: FontWeight.w700)),
          const SizedBox(height: 6),
          Text(_error ?? '',
              textAlign: TextAlign.center,
              style: const TextStyle(color: Colors.white54, fontSize: 12)),
          const SizedBox(height: 18),
          FilledButton(onPressed: _load, child: const Text('Retry')),
          TextButton(onPressed: _settings, child: const Text('Change server')),
        ]),
      ),
    );
  }
}
