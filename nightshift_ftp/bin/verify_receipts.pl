#!/usr/bin/perl
# 从回单中提取可复核的命令-回复码链、覆盖结论与传输哈希。
use strict;
use warnings;
use JSON::PP ();
use File::Basename qw(basename);

my $dir = shift // 'receipts';
my @files = sort glob("$dir/*.json");
@files = grep { basename($_) ne 'history_store.json' } @files;

for my $f (@files) {
    open my $fh, '<', $f or die "$f: $!";
    local $/;
    my $r = JSON::PP->new->utf8->decode(<$fh>);
    close $fh;

    print "### $r->{run_id}  vendor=$r->{vendor}  verdict=$r->{verdict}\n";
    print "  FEAT code=$r->{feat}{code} mlsd_declared=$r->{feat}{mlsd_declared}\n";

    for my $c (@{ $r->{coverage} }) {
        my $order = join('->', @{ $c->{attempt_order} });
        printf "  dir=%-3s order=[%s] covered=%d method=%s empty=%s reason=%s hint=%s\n",
            $c->{dir}, $order, $c->{covered},
            $c->{method} // '-',
            defined $c->{empty} ? $c->{empty} : '-',
            $c->{reason}, $c->{hint_source};
    }

    for my $s (@{ $r->{steps} }) {
        next unless $s->{command} =~ /^(MLSD|NLST|RETR)$/;
        my $line = sprintf("    s%s %-4s %-22s code=%s lines=%s verdict=%s",
            $s->{session}, $s->{command},
            $s->{arg} // '', $s->{code},
            exists $s->{data_lines} ? $s->{data_lines} : '-',
            $s->{verdict});
        if ($s->{sha256}) {
            $line .= " sha256=" . substr($s->{sha256}, 0, 12) . ".. bytes=$s->{bytes}";
        }
        print "$line\n";
    }
    print "\n";
}
