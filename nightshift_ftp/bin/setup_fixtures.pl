#!/usr/bin/perl
# 生成夹具目录树与各场景的替身行为配置。
# 两家供方的 banner 与 FEAT 完全相同，差异只体现在按目录配置的行为上。
use strict;
use warnings;
use FindBin qw($Bin);
use JSON::PP ();
use File::Path qw(make_path);
use File::Spec ();
use File::Basename ();

my $base = "$Bin/..";
my $fix  = "$base/fixtures";
my $scn  = "$base/scenarios";

my $banner = [
    '220-common-gateway FTP ready (build 2026.12, shared image)',
    '220 capability advertisement follows FEAT; directory behavior per site',
];
my $feat = [
    'UTF8', 'EPRT', 'EPSV', 'PASV', 'SIZE', 'MDTM',
    'REST STREAM', 'MLST type*;size*;modify*;', 'MLSD',
];

sub write_file {
    my ($path, $content) = @_;
    make_path(File::Basename::dirname($path));
    open my $fh, '>:raw', $path or die "$path: $!";
    print $fh $content;
    close $fh;
}

sub write_config {
    my ($name, $config) = @_;
    open my $fh, '>:utf8', "$scn/$name" or die "$name: $!";
    print $fh JSON::PP->new->utf8->pretty->canonical(1)->encode($config);
    close $fh;
}

# ---------- 夹具目录树 ----------
make_path("$fix/jia_r1/A", "$fix/jia_r1/B", "$fix/jia_r2/A");
make_path("$fix/yi_r1/A");

write_file("$fix/jia_r1/A/night_batch_A1.csv", "id,amount\n1,100\n2,200\n");
write_file("$fix/jia_r1/A/notes_A.txt", "vendor jia site A round1 payload\n");
write_file("$fix/jia_r1/B/night_batch_B1.csv", "id,amount\n9,900\n");
write_file("$fix/jia_r1/B/notes_B.txt", "vendor jia site B payload (listing aborts)\n");
# jia_r2/A 保持为空目录，用于"完整空表"场景

write_file("$fix/yi_r1/A/yi_daily_1.csv", "sku,qty\nX1,7\nX2,9\n");
write_file("$fix/yi_r1/A/yi_manifest.txt", "vendor yi site A payload\n");

# ---------- 场景配置 ----------
# 第一轮：甲 A 的 MLSD 完整；甲 B 在 150 后 426；乙 A 明确 502。
write_config('jia_round1.json', {
    banner => $banner,
    feat   => $feat,
    root   => "$fix/jia_r1",
    mlsd   => { '/A' => 'ok', '/B' => '426' },
    nlst   => { '/A' => 'ok', '/B' => 'ok' },
});

write_config('yi_round1.json', {
    banner => $banner,
    feat   => $feat,
    root   => "$fix/yi_r1",
    mlsd   => { '/A' => '502' },
    nlst   => { '/A' => 'ok' },
});

# 第二轮：甲原账号重连，A 为完整空表；B 维持 426 配置。
write_config('jia_round2.json', {
    banner => $banner,
    feat   => $feat,
    root   => "$fix/jia_r2",
    mlsd   => { '/A' => 'ok', '/B' => '426' },
    nlst   => { '/A' => 'ok', '/B' => 'ok' },
});

# 第二轮：乙复用模板，行为不变，NLST 成功并取文件。
write_config('yi_round2.json', {
    banner => $banner,
    feat   => $feat,
    root   => "$fix/yi_r1",
    mlsd   => { '/A' => '502' },
    nlst   => { '/A' => 'ok' },
});

# 变异一：甲 B 的 MLSD 从 426 改为 502（NLST 仍可用）。
write_config('jia_mutated.json', {
    banner => $banner,
    feat   => $feat,
    root   => "$fix/jia_r1",
    mlsd   => { '/A' => 'ok', '/B' => '502' },
    nlst   => { '/A' => 'ok', '/B' => 'ok' },
});

# 变异二：乙 A 的 NLST 终态改为 426（MLSD 仍是 502）。
write_config('yi_mutated.json', {
    banner => $banner,
    feat   => $feat,
    root   => "$fix/yi_r1",
    mlsd   => { '/A' => '502' },
    nlst   => { '/A' => '426' },
});

print "fixtures and scenarios ready under $base\n";
