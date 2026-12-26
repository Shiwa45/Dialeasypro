// Target vs Achievement for the signed-in agent — the app's Reports screen.
//
// Reads /reports/targets/me/: today, this week, this month, this year and
// since joining, sales (₹, deal value of leads converted) and calls, with the
// next step to take ("Achieve ₹… more to reach your minimum target …").
import 'package:flutter/material.dart';
import 'package:intl/intl.dart';

import '../../core/theme/colors.dart';
import '../../core/widgets/widgets.dart';

final _inr = NumberFormat.currency(locale: 'en_IN', symbol: '₹', decimalDigits: 0);
final _num = NumberFormat.decimalPattern('en_IN');

String _money(dynamic v) => _inr.format((v as num?) ?? 0);
String _count(dynamic v) => _num.format(((v as num?) ?? 0).round());

Color _tone(num? pct) {
  if (pct == null) return AppColors.text3;
  if (pct >= 100) return AppColors.won;
  if (pct >= 60) return AppColors.brass;
  return AppColors.hot;
}

const _order = ['today', 'week', 'month', 'year', 'since_joining'];

class TargetAchievementCard extends StatefulWidget {
  final Map<String, dynamic> data;
  const TargetAchievementCard({super.key, required this.data});

  @override
  State<TargetAchievementCard> createState() => _TargetAchievementCardState();
}

class _TargetAchievementCardState extends State<TargetAchievementCard> {
  String _period = 'month';

  @override
  Widget build(BuildContext context) {
    final data = widget.data;
    final periods = (data['periods'] as Map?)?.cast<String, dynamic>() ?? const {};
    final labels = (data['period_labels'] as Map?)?.cast<String, dynamic>() ?? const {};
    final guidance = (data['guidance'] as List?) ?? const [];
    final block = (periods[_period] as Map?)?.cast<String, dynamic>() ?? const {};
    final sales = (block['sales'] as Map?)?.cast<String, dynamic>() ?? const {};
    final calls = (block['calls'] as Map?)?.cast<String, dynamic>() ?? const {};
    final hasTarget = data['has_target'] == true;

    return BrutalCard(
      padding: const EdgeInsets.all(16),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          const Icon(Icons.track_changes, size: 18, color: AppColors.brand),
          const SizedBox(width: 8),
          const Expanded(
            child: Text('Target vs Achievement',
                style: TextStyle(fontFamily: kFontFamily, fontWeight: FontWeight.w700, fontSize: 14, color: AppColors.brand)),
          ),
          if (hasTarget && data['days_left_in_month'] != null)
            Text('${data['days_left_in_month']} days left', style: AppTextStyles.caption),
        ]),
        const SizedBox(height: 12),
        SingleChildScrollView(
          scrollDirection: Axis.horizontal,
          child: Row(children: [
            for (final p in _order)
              Padding(
                padding: const EdgeInsets.only(right: 6),
                child: ChoiceChip(
                  label: Text('${labels[p] ?? p}', style: const TextStyle(fontSize: 12)),
                  selected: _period == p,
                  onSelected: (_) => setState(() => _period = p),
                  selectedColor: AppColors.brand50,
                  visualDensity: VisualDensity.compact,
                ),
              ),
          ]),
        ),
        const SizedBox(height: 14),
        _Metric(
          title: 'Sales',
          achieved: _money(sales['achieved']),
          target: sales['target'] == null ? null : _money(sales['target']),
          pct: sales['pct'] as num?,
          footnote: '${sales['deals'] ?? 0} deal${sales['deals'] == 1 ? '' : 's'}'
              '${sales['remaining'] != null && (sales['remaining'] as num) > 0 ? ' · ${_money(sales['remaining'])} to go' : ''}',
        ),
        const SizedBox(height: 14),
        _Metric(
          title: 'Calls',
          achieved: _count(calls['achieved']),
          target: calls['target'] == null ? null : _count(calls['target']),
          pct: calls['pct'] as num?,
          footnote: '${_count(calls['connected'])} connected'
              '${calls['remaining'] != null && (calls['remaining'] as num) > 0 ? ' · ${_count(calls['remaining'])} to go' : ''}',
        ),
        if (guidance.isNotEmpty) ...[
          const SizedBox(height: 14),
          for (final g in guidance)
            _GuidanceLine(
              tone: ((g as Map)['tone'] as String?) ?? 'info',
              text: (g['text'] as String?) ?? '',
            ),
        ],
      ]),
    );
  }
}

class _Metric extends StatelessWidget {
  final String title;
  final String achieved;
  final String? target;
  final num? pct;
  final String footnote;
  const _Metric({required this.title, required this.achieved, required this.target, required this.pct, required this.footnote});

  @override
  Widget build(BuildContext context) {
    final p = (pct ?? 0).clamp(0, 100) / 100;
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Row(children: [
        Text(title.toUpperCase(), style: AppTextStyles.caption.copyWith(fontWeight: FontWeight.w700, letterSpacing: 0.6)),
        const Spacer(),
        Text(pct == null ? '—' : '${pct!.toStringAsFixed(pct! % 1 == 0 ? 0 : 1)}%',
            style: TextStyle(fontFamily: kFontFamily, fontWeight: FontWeight.w800, fontSize: 13, color: _tone(pct))),
      ]),
      const SizedBox(height: 4),
      Text.rich(TextSpan(children: [
        TextSpan(text: achieved, style: AppTextStyles.h3.copyWith(fontWeight: FontWeight.w800)),
        TextSpan(text: target == null ? '  · no target' : '  / $target', style: AppTextStyles.caption),
      ])),
      const SizedBox(height: 6),
      ClipRRect(
        borderRadius: BorderRadius.circular(99),
        child: LinearProgressIndicator(
          value: p.toDouble(), minHeight: 7,
          backgroundColor: AppColors.sunken, valueColor: AlwaysStoppedAnimation(_tone(pct)),
        ),
      ),
      const SizedBox(height: 4),
      Text(footnote, style: AppTextStyles.caption),
    ]);
  }
}

class _GuidanceLine extends StatelessWidget {
  final String tone;
  final String text;
  const _GuidanceLine({required this.tone, required this.text});

  @override
  Widget build(BuildContext context) {
    final (Color bg, Color fg, IconData icon) = switch (tone) {
      'done' => (AppColors.wonBg, AppColors.won, Icons.check_circle),
      'warn' => (AppColors.warmBg, AppColors.warm, Icons.warning_amber_rounded),
      'push' => (AppColors.brand50, AppColors.brandInk, Icons.flag),
      _ => (AppColors.sunken, AppColors.text2, Icons.info_outline),
    };
    return Container(
      margin: const EdgeInsets.only(bottom: 6),
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
      decoration: BoxDecoration(color: bg, borderRadius: BorderRadius.circular(10)),
      child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Icon(icon, size: 16, color: fg),
        const SizedBox(width: 8),
        Expanded(child: Text(text, style: TextStyle(fontFamily: kFontFamily, fontSize: 12.5, fontWeight: FontWeight.w600, color: fg))),
      ]),
    );
  }
}
