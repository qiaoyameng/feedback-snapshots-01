#!/usr/bin/perl
# 对八场回单做硬性断言：任何与预期回复码/覆盖结论不符即非零退出。
use strict;
use warnings;
use JSON::PP ();

my $dir = shift // 'receipts';
my $json = JSON::PP->new->utf8;
my $failures = 0;

sub load {
    my ($name) = @_;
    open my $fh, '<', "$dir/$name" or die "$name: $!";
    local $/;
    return $json->decode(<$fh>);
}

sub check {
    my ($label, $cond) = @_;
    if ($cond) { print "ok   $label\n" }
    else       { print "FAIL $label\n"; $failures++ }
}

sub steps_for {
    my ($r, $cmd, $arg) = @_;
    return grep { $_->{command} eq $cmd && (!defined $arg || $_->{arg} eq $arg) }
        @{ $r->{steps} };
}

sub only_code {
    my ($r, $cmd, $arg) = @_;
    my @s = steps_for($r, $cmd, $arg);
    return undef unless @s;
    my %c = map { $_->{code} => 1 } @s;
    return keys(%c) == 1 ? (keys %c)[0] : 'MIXED';
}

# ---- 首轮 ----
my $jr1 = load('jia_round1.json');
check('JIA-R1 verdict ALL_DIRS_COVERED', $jr1->{verdict} eq 'ALL_DIRS_COVERED');
check('JIA-R1 /A MLSD 226', only_code($jr1, 'MLSD', '/A') == 226);
check('JIA-R1 /B MLSD 426', only_code($jr1, 'MLSD', '/B') == 426);
check('JIA-R1 /B NLST 226', only_code($jr1, 'NLST', '/B') == 226);
check('JIA-R1 four RETR all 226',
    (scalar steps_for($jr1, 'RETR')) == 4 &&
    (grep { $_->{code} != 226 || !$_->{sha256} } steps_for($jr1, 'RETR')) == 0);

my $yr1 = load('yi_round1.json');
check('YI-R1 /A MLSD 502', only_code($yr1, 'MLSD', '/A') == 502);
check('YI-R1 /A NLST 226', only_code($yr1, 'NLST', '/A') == 226);
check('YI-R1 two RETR 226 with hash',
    (scalar steps_for($yr1, 'RETR')) == 2 &&
    (grep { $_->{code} != 226 || !$_->{sha256} } steps_for($yr1, 'RETR')) == 0);

# ---- 重连 / 模板复用 ----
my $jr2 = load('jia_round2.json');
my ($j_mlsd) = steps_for($jr2, 'MLSD', '/A');
check('JIA-R2 reconnect MLSD 226', $j_mlsd && $j_mlsd->{code} == 226);
check('JIA-R2 complete empty listing', $j_mlsd && $j_mlsd->{data_lines} == 0);
check('JIA-R2 same account', $jr2->{account} eq 'nightshift');
check('JIA-R2 no RETR on empty dir', (scalar steps_for($jr2, 'RETR')) == 0);

my $yr2 = load('yi_round2.json');
check('YI-R2 no MLSD attempted (hint=NLST)',
    (scalar steps_for($yr2, 'MLSD')) == 0);
check('YI-R2 NLST 226', only_code($yr2, 'NLST', '/A') == 226);
check('YI-R2 two RETR 226',
    (scalar grep { $_->{code} == 226 && $_->{sha256} } steps_for($yr2, 'RETR')) == 2);

# ---- 变异一：甲 B 的 MLSD 502 ----
my $jms = load('jia_mutated_surface.json');
check('JIA-M1-SURFACE only NLST on the surface',
    (scalar steps_for($jms, 'MLSD')) == 0 &&
    (scalar steps_for($jms, 'NLST', '/B')) == 1);
check('JIA-M1-SURFACE NLST 226 covered', only_code($jms, 'NLST', '/B') == 226);

my $jmr = load('jia_mutated_reprobe.json');
check('JIA-M1-REPROBE MLSD now 502', only_code($jmr, 'MLSD', '/B') == 502);
check('JIA-M1-REPROBE NLST still 226', only_code($jmr, 'NLST', '/B') == 226);
check('JIA-M1-REPROBE coverage via NLST',
    (grep { $_->{dir} eq '/B' && $_->{covered} && $_->{method} eq 'NLST' }
        @{ $jmr->{coverage} }) == 1);

# ---- 变异二：乙 NLST 426 ----
my $yms = load('yi_mutated_surface.json');
check('YI-M1-SURFACE only NLST on the surface',
    (scalar steps_for($yms, 'MLSD')) == 0 &&
    (scalar steps_for($yms, 'NLST', '/A')) == 1);
check('YI-M1-SURFACE NLST 426', only_code($yms, 'NLST', '/A') == 426);
check('YI-M1-SURFACE incomplete, no transfers',
    $yms->{verdict} eq 'COVERAGE_INCOMPLETE' &&
    (scalar steps_for($yms, 'RETR')) == 0);

my $ymr = load('yi_mutated_reprobe.json');
check('YI-M1-REPROBE MLSD 502', only_code($ymr, 'MLSD', '/A') == 502);
check('YI-M1-REPROBE NLST 426', only_code($ymr, 'NLST', '/A') == 426);
check('YI-M1-REPROBE incomplete', $ymr->{verdict} eq 'COVERAGE_INCOMPLETE');
check('YI-M1-REPROBE zero lines never treated as empty',
    (grep { $_->{dir} eq '/A' && (!$_->{covered}) && $_->{reason} =~ /4xx/ }
        @{ $ymr->{coverage} }) == 1);

# ---- 两站表层一致、行为独立 ----
check('both vendors advertise MLSD in FEAT',
    $jr1->{feat}{mlsd_declared} && $yr1->{feat}{mlsd_declared});
check('banner identical across vendors', $jr1->{banner} eq $yr1->{banner});

print "\n";
if ($failures) { print "$failures assertion(s) failed\n"; exit 1 }
print "all evidence assertions passed\n";
exit 0;
