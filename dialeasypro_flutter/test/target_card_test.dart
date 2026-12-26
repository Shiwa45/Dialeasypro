import 'package:dialeasypro/features/reports/target_card.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

Map<String, dynamic> _cell(num a, num? t, Map<String, dynamic> extra) => {
      'target': t, 'achieved': a, 'pct': t == null ? null : (a / t * 1000).round() / 10,
      'remaining': t == null ? null : (t - a > 0 ? t - a : 0), ...extra,
    };

Map<String, dynamic> _block(num s, num? st, num c, num? ct) => {
      'sales': _cell(s, st, {'deals': 2}),
      'calls': _cell(c, ct, {'connected': 10}),
    };

void main() {
  testWidgets('shows the month by default, switches period and lists guidance', (tester) async {
    final data = {
      'has_target': true,
      'days_left_in_month': 7,
      'period_labels': {'today': 'Today', 'week': 'This week', 'month': 'December 2026', 'year': 'FY 2026-27', 'since_joining': 'Since joining'},
      'periods': {
        'today': _block(5000, 9677, 38, 50),
        'week': _block(60000, 67742, 190, 300),
        'month': _block(245000, 300000, 820, 1300),
        'year': _block(1715000, 3600000, 6400, 15600),
        'since_joining': _block(1470000, 2040000, 5900, 9000),
      },
      'guidance': [
        {'tone': 'push', 'text': 'Achieve ₹55,000 more to reach your minimum target of this month'},
        {'tone': 'done', 'text': 'Daily call target done'},
      ],
    };
    await tester.pumpWidget(MaterialApp(home: Scaffold(body: SingleChildScrollView(child: TargetAchievementCard(data: data)))));
    expect(find.text('Target vs Achievement'), findsOneWidget);
    expect(find.textContaining('₹2,45,000'), findsOneWidget);
    expect(find.textContaining('81.7%'), findsOneWidget);
    expect(find.textContaining('Achieve ₹55,000 more'), findsOneWidget);

    await tester.tap(find.text('Today'));
    await tester.pumpAndSettle();
    expect(find.textContaining('₹5,000'), findsOneWidget);
  });

  testWidgets('an agent with no target sees "no target"', (tester) async {
    final data = {
      'has_target': false,
      'period_labels': {'today': 'Today', 'week': 'This week', 'month': 'Dec', 'year': 'FY', 'since_joining': 'Since joining'},
      'periods': {for (final p in ['today', 'week', 'month', 'year', 'since_joining']) p: _block(0, null, 3, null)},
      'guidance': [{'tone': 'info', 'text': 'No target set yet.'}],
    };
    await tester.pumpWidget(MaterialApp(home: Scaffold(body: SingleChildScrollView(child: TargetAchievementCard(data: data)))));
    expect(find.textContaining('no target'), findsNWidgets(2));
  });
}
